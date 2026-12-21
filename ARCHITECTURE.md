# Tomato Live — Architecture

Tomato Live is a modular monolith backend with three independently runnable processes (API, Celery dispatch worker, and Celery Beat scheduler) backed by PostgreSQL and Redis. It is designed for a single-city workload target of 50,000 orders/day (~0.58 orders/s average, burst-ready for concurrent location pings and parallel dispatch races).

## System Overview

```mermaid
flowchart LR
  Clients["Customers / Restaurants / Riders / Admin"] -->|HTTPS + Bearer JWT| API["FastAPI (app/main.py)"]
  Provider["Payment Provider"] -->|Signed raw body| API
  API -->|Transactions + row locks| PG[(PostgreSQL)]
  API -->|GEO + 60s heartbeat + rate limit| Redis[(Redis)]
  Beat["Celery Beat (0.5s outbox / 3s recover)"] -->|Schedule| Redis
  Redis -->|Broker queue| Worker["Celery Worker (app/worker.py)"]
  Worker -->|Skip-locked outbox & dispatch| PG
  Worker -->|GEOSEARCH + Pub/Sub invalidation| Redis
  Redis -->|Pub/Sub invalidation| API
  API -->|SSE snapshots + ETA| Clients
  API -->|Scoped read-only tools| OpenAI["OpenAI (optional)"]
```

**Core principle:** PostgreSQL is the single source of truth for order state, payments, offers, capacity, and assignments. Redis is used only for fast geospatial indexing, 60-second heartbeat TTLs, sliding-window rate limiting, Celery task transport, and SSE invalidation notifications. Redis availability alone never authorizes an assignment.

## Process & Module Map

| File | Responsibility |
|---|---|
| `app/main.py` | FastAPI app, request correlation IDs, unified error envelope, Redis sliding-window rate limits, CORS, health probes (`/health`, `/health/live`, `/health/ready`), Prometheus `/metrics`. |
| `app/core.py` | Validated `pydantic-settings` config, SQLAlchemy connection pool, sync/async Redis clients, parameterized query helpers, order locking, outbox/audit emitter. |
| `app/auth.py` | Argon2 password hashing, HS256 access/refresh JWTs with single-use refresh rotation & logout revocation, RBAC & ownership guards, `POST /api/eval/actors` (gated by `ENABLE_EVAL_HOOKS=true`). |
| `app/orders.py` | Order creation with advisory-lock idempotency, strict state machine (`PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` and pre-pickup `CANCELLED`), payment gate, raw-body HMAC-SHA256 webhook verification. |
| `app/location.py` | Atomic Redis Lua script for rider pings (`GEOADD`, `ZADD`, `SET ... EX 60`, stale timestamp rejection), Haversine + road-factor ETA engine, authoritative order snapshot builder. |
| `app/riders.py` | Rider profile, availability toggle, location ingestion endpoint, active unexpired offer inbox, concurrency-safe offer accept/reject transaction. |
| `app/worker.py` | Transactional outbox publisher (`publish`), async nearest-rider dispatch (`dispatch`), 30-second offer expiry (`expire`), periodic stranded-order/offer recovery (`recover`), batching & surge heuristics. |
| `app/tracking.py` | Authenticated Server-Sent Events (`GET /api/orders/{id}/track`) using Redis Pub/Sub invalidation with authoritative snapshot reconciliation every 5 seconds. |
| `app/support.py` | Grounded AI support (`POST /api/support/ask`) with 8 read-only ownership-checked tools, deterministic delay classification, real OpenAI tool calling, and deterministic fallback. |
| `app/admin.py` | Operational dashboard metrics, live fleet view, delay alert listing, and Prometheus gauge collection. |
| `app/hosted.py` | Single-instance supervisor for Render evaluation deployment (runs Alembic migrations, Celery worker, Celery Beat, and Uvicorn). |

## Data Model & Database Invariants

Schema defined in `migrations/versions/initial.py` across 18 tables:

- **Identity & access:** `users`, `refresh_tokens`, `customers`, `restaurants`, `riders`
- **Orders & idempotency:** `orders`, `order_items`, `order_status_history`, `idempotency_keys`
- **Payments:** `payments`, `payment_webhook_events`
- **Dispatch & reliability:** `dispatch_offers`, `dispatch_attempts`, `rider_assignments`, `outbox_events`
- **Observability & support:** `delivery_delay_events`, `support_queries`, `audit_logs`

Hard PostgreSQL invariants:
1. **At most one assignment per order:** `rider_assignments(order_id)` is the primary key.
2. **At most one pending offer per order:** partial unique index `on dispatch_offers(order_id) where status='PENDING'`.
3. **Capacity never violated:** `check(active_orders between 0 and capacity)` on `riders`.
4. **Unique payment event:** `payment_webhook_events(id)` is the primary key, plus `payments(order_id)` primary key (one payment per order).
5. **Scoped idempotency:** `idempotency_keys` primary key on `(customer_id, endpoint, key)` with SHA-256 request fingerprint and saved HTTP 201 response payload.

All timestamps are UTC `timestamptz` and all money values are integer minor units (`bigint`).

## Key Walkthrough Questions

### 1. How do you prevent double assignment and capacity violations?

Every mutation acquires PostgreSQL row locks in one strict global order: **order → rider → offer** (`SELECT ... FOR UPDATE`).

Inside `decide()` (`app/riders.py`):
1. Look up the offer's `order_id` scoped to the authenticated `rider_id`.
2. Lock `orders`, then `riders`, then `dispatch_offers`.
3. Re-read the offer: if it is already `ACCEPTED`, return the existing order idempotently without incrementing capacity again.
4. Confirm `status == 'PENDING'`, order is `READY`, `PAID`, and has no `assigned_rider_id`.
5. Confirm rider is `available`, `active_orders < capacity`, has a live Redis heartbeat (`loc:{id}` exists), and passes route compatibility when batching is enabled.
6. Run a guarded update checking `expires_at > clock_timestamp()` **after** lock acquisition.
7. Atomically increment `riders.active_orders`, insert into `rider_assignments`, update `orders.assigned_rider_id`, and emit `rider_assigned` to `outbox_events` and `audit_logs` in the same transaction.

Even if two workers dispatch simultaneously or multiple riders race on competing offers, PostgreSQL serializes the critical section and the primary-key / partial-unique / CHECK constraints enforce zero double assignments and zero capacity violations.

### 2. What happens when a rider accepts after the 30-second timeout?

- The acceptance transaction checks `expires_at > clock_timestamp()` using the **real database wall clock after acquiring locks**—never a stale transaction-start timestamp (`now()`).
- If the deadline has passed (even while blocked waiting for a row lock), the guarded update matches zero rows and the API returns HTTP `409` with `OFFER_EXPIRED`.
- A countdown task (`expire.apply_async(..., countdown=30)`) and the periodic Beat sweep (`recover` every 3 seconds) mark overdue pending offers `EXPIRED`, record the attempt in `dispatch_attempts`, and enqueue a new `dispatch` event in `outbox_events` to offer the order to the next eligible rider with an expanding search radius (`DISPATCH_RADIUS_KM` up to `DISPATCH_MAX_RADIUS_KM`).

### 3. How do rider location writes scale?

- Five-second location pings (`POST /api/riders/{id}/location`) are **not written to PostgreSQL**.
- Instead, `app/location.py` executes a single atomic Redis Lua script that:
  1. Rejects out-of-order pings when a newer client timestamp is already stored.
  2. Reads authoritative Redis server time (`TIME`).
  3. Updates the geospatial index (`GEOADD geo lng lat rider_id`).
  4. Records server receipt time in the `seen` sorted set.
  5. Writes `loc:{rider_id}` JSON with a **60-second TTL** (`EX 60`).
- Riders who stop pinging automatically lose their `loc:{rider_id}` key after 60 seconds, so both candidate selection (`worker.py`) and offer acceptance (`riders.py`) immediately treat them as offline without relying solely on a cleanup job.
- Active orders assigned to the rider receive a lightweight `track:{order_id}` Redis Pub/Sub invalidation signal.

### 4. What happens if the dispatch worker crashes?

- When a restaurant marks an order `READY`, `app/orders.py` commits the status change, history record, and a `dispatch` row in `outbox_events` inside **one PostgreSQL transaction**. Dispatch never runs synchronously inside the HTTP request.
- Celery Beat runs `publish()` every 0.5 seconds using `FOR UPDATE SKIP LOCKED` to claim and enqueue unpublished outbox rows.
- Celery runs with `task_acks_late=True` and `worker_prefetch_multiplier=1`. If a worker crashes mid-task, Beat's `recover()` sweep (every 3 seconds) re-enqueues expired offers and any `READY` order without a rider or pending offer.
- All dispatch consumers are idempotent and re-verify order state under lock.

## Payment Verification Flow

1. Read raw HTTP request bytes before JSON parsing (`app/orders.py`).
2. Parse `X-Signature: t=<unix>,v1=<hex>` and reject timestamps outside `±WEBHOOK_TOLERANCE_SECONDS` (default 300s).
3. Compute `HMAC-SHA256(PAYMENT_WEBHOOK_SECRET, "<t>.<raw_body>")` and verify with `hmac.compare_digest`.
4. Lock the target order row and insert `(id, fingerprint, order_id)` into `payment_webhook_events` with `ON CONFLICT DO NOTHING`.
   - Authentic byte-identical retry → HTTP `200 {"received": true, "duplicate": true}` with no repeated effect.
   - Reused event ID with altered payload → HTTP `409 EVENT_REUSED`.
5. Verify order `total == amount`, `status == 'PLACED'`, and `payment_status == 'UNPAID'`; then atomically insert `payments` and set `payment_status = 'PAID'`.
6. Restaurants cannot transition an unpaid order to `ACCEPTED` (`409 PAYMENT_REQUIRED`).

## Real-Time Tracking & ETA

- `GET /api/orders/{id}/track` authenticates the customer, verifies ownership, subscribes to Redis Pub/Sub channel `track:{order_id}` **before** reading the initial snapshot (avoiding missed updates between snapshot and subscribe), and emits `order_snapshot`, `status_update`, `rider_assigned`, `location_update`, `eta_update`, `delivery_delayed`, `rider_offline`, `heartbeat`, and `order_delivered`.
- Because Redis Pub/Sub is not durable, the stream re-reads authoritative state from PostgreSQL and Redis on every notification and every 5 seconds.
- ETA sums Haversine leg distances (with `1.3x` road factor, `25 km/h` average speed, and `60 s` per stop), including earlier assigned ready orders when batching is active. Terminal orders never include live coordinates.

## Grounded AI Support

- `POST /api/support/ask` exposes 8 read-only, ownership-checked tools bound strictly to the requested `order_id`: `get_order_details`, `get_order_status`, `get_payment_status`, `get_rider_location`, `get_order_eta`, `get_dispatch_history`, `get_delay_reason`, and `get_order_timeline`.
- When `OPENAI_API_KEY` is configured, it performs genuine OpenAI tool-calling execution with strict argument validation (`order_id` enum locked to the owned order) and treats user/tool text as untrusted data.
- When no key is configured or the model call fails/times out, it returns a clearly marked `mode: "deterministic"` response built from the same authorized tools and deterministic delay rules (`PAYMENT_PENDING`, `RESTAURANT_ACCEPTANCE_DELAY`, `RESTAURANT_PREPARATION_DELAY`, `RIDER_UNAVAILABLE`, `OFFER_EXPIRED`, `RIDER_OFFLINE`, `PICKUP_DELAY`, `DELIVERY_ROUTE_DELAY`, `UNKNOWN`, `NONE`).

## Bonus Features

- **Order batching (`ENABLE_BATCHING`):** Checks pickup proximity, delivery direction, extra detour (`DETOUR_KM`, default 3 km), and max elapsed promise window (30 min) while strictly enforcing `riders.capacity`.
- **Surge-aware assignment (`ENABLE_SURGE`):** Computes zone demand-to-supply ratio (`ZONE_DEGREES`, default 0.05) and applies a bounded utilization penalty in ranking without changing order totals.
- **Distributed rate limiting (`ENABLE_RATE_LIMITING`):** Redis Lua sliding-window counters scoped by IP and route group (`auth`, `support`, `location`, `orders`, `general`), returning HTTP `429` with `Retry-After: 60` while exempting signed payment webhooks.

## Scaling & Deployment Notes

- On Render (`render.yaml`), `python -m app.hosted` runs Alembic migrations, one Celery worker (`-P threads -c 4`), one Celery Beat scheduler, and Uvicorn in a single instance with PostgreSQL and Key Value (Redis).
- For multi-instance production deployments (`docker-compose.yml`), scale API and Celery workers horizontally while keeping **exactly one** Beat scheduler, terminate TLS at a reverse proxy with proxy buffering disabled for SSE (`flush_interval -1` / `X-Accel-Buffering: no`), set `APP_ENV=production`, disable evaluation hooks, and rotate secrets independently.

## Key Trade-offs

| Decision | Chosen Approach | Alternative Considered | Trade-off |
|---|---|---|---|
| **Service topology** | Modular monolith with separate API, worker, and Beat processes | Microservices + Kafka | Strong single-database ACID transactions, simpler ops, and zero distributed 2PC overhead; scales cleanly for 50k orders/day before needing service splits. |
| **Data stores** | PostgreSQL as source of truth + Redis for GEO/TTLs/Pub-Sub/queue | Redis-only or PostGIS-only | Keeps 5-second rider pings off Postgres while guaranteeing zero double assignments via row locks and constraints; adds one extra datastore to operate and monitor. |
| **Real-time transport** | SSE (`text/event-stream`) with Redis Pub/Sub invalidation + 5s authoritative DB re-read | WebSockets or Kafka consumer streams | Works over standard HTTP/proxies, simple client reconnect, and recovers missed messages automatically via snapshots; unidirectional and may coalesce rapid intermediate pings. |
| **Dispatch locking** | Strict `order → rider → offer` `SELECT FOR UPDATE` + `clock_timestamp()` + DB constraints | Redis distributed locks (`Redlock`) | Eliminates split-brain/expiry race bugs completely; serializes hot-row contention in Postgres, which is negligible per-order and per-rider at city scale. |
| **ETA estimation** | Haversine distance × `1.3` road factor at `25 km/h` + `60s` per stop | External road-routing API (Google Maps / Mapbox) | Zero external cost, deterministic offline behavior, and low latency; less accurate during traffic spikes or one-way road detours. |
| **Database hosting** | Neon PostgreSQL 16 (direct URI, `aws-us-west-2`) | Render free Postgres | Works over IPv4 in the same Oregon region, leaves Render's single free DB slot untouched, and avoids Render's 30-day free DB expiry; cold compute wake-up can add slight first-query latency. |
| **Evaluation hosting** | Single-instance `app/hosted.py` supervisor on Render free tier | Dedicated multi-container VM | Zero cost and fast deployment for evaluation; sleeps after inactivity (~50s cold start) and shares CPU/RAM across API, worker, and Beat. |
| **Evaluation hooks & totals** | `ENABLE_EVAL_HOOKS=true` and client-supplied totals in `evaluation` env only | Production menu catalog + mandatory onboarding | Enables exact automated grader compatibility while startup guards (`app/core.py`) refuse evaluation settings outside `APP_ENV=evaluation`. Commercial use requires server-side menu pricing and refunds. |
