# Tomato Live

> **Live Evaluation Deployment**
> - **Backend API (Render):** https://tomato-live-api.onrender.com
> - **Swagger / OpenAPI Docs:** https://tomato-live-api.onrender.com/docs
> - **Readiness Check:** https://tomato-live-api.onrender.com/health/ready
> - **Frontend Dashboard (Vercel):** https://tomato-live.vercel.app
> - **Architecture & Walkthrough:** [ARCHITECTURE.md](ARCHITECTURE.md)
>
> *Live E2E verification (2026-12-21): 43/43 checks passed in 11.77s against Neon PostgreSQL 16 + Render Valkey + Render Celery/Beat + FastAPI (0.57s async dispatch latency, CORS verified for Vercel, SSE `order_snapshot`, HMAC webhook verification/replay, idempotent order creation & offer acceptance, grounded AI support, and capacity release).*

Tomato Live connects a paid restaurant order to a nearby courier and lets the customer track it through delivery. Restaurants can manage their kitchen queue, riders can respond to expiring offers, and operations staff can inspect delays and fleet capacity. The design target is 50,000 orders per city per day (0.58/s average). The burst tests below do not establish sustained city-scale capacity.

## Run a disposable evaluation

Use Docker with Compose 2.24.4+, OpenSSL, Python 3.12, uv and Make. Start with a clean directory and free loopback ports 5432, 6379 and 8000.

```sh
sh scripts/setup.sh evaluation
make install
make up
. .venv/bin/activate
curl -fsS http://127.0.0.1:8000/health/ready
make check
bash docs/example.sh   # also needs curl with --json and jq
python scripts/simulator.py --base-url http://localhost:8000 --riders 100 --orders 300 --restaurants 10 --duration 120 --capacity 2
python -m locust -f load_tests/locustfile.py --headless -u 2 -r 2 -t 15s --host http://localhost:8000
```

Run each benchmark on an isolated database and Redis instance. Other online riders can take offers. The simulator defaults to 200 orders. It sends pings, ignores or rejects some offers, stops one rider’s pings, tracks representative orders, and checks PostgreSQL when DATABASE_URL is present. Use the matching local database. Increase Locust users and ramp rate for longer stress tests. Headless runs can leave unfinished orders when the timer ends.

[Swagger](http://127.0.0.1:8000/docs) · [OpenAPI](http://127.0.0.1:8000/openapi.json) · [Prometheus](http://127.0.0.1:8000/metrics)

The setup script refuses to overwrite .env. Without the evaluation argument it generates ordinary development secrets and disables public actor creation and simulated payments. Never reuse evaluation data or the public test key for real orders.

### Processes and UI

For host development, run the following from the repository root with the virtual environment activated. Use separate terminals for the last three commands.

```sh
docker compose -f docker-compose.yml -f local.yml up -d --wait postgres redis
alembic upgrade head
uvicorn app.main:app --no-access-log
celery -A app.worker:celery worker -P threads -c 8 -l WARNING
celery -A app.worker:celery beat -s /tmp/tomato-beat
```

For the optional React, TypeScript, Tailwind and Leaflet UI, run `cd frontend && npm ci && npm run dev` with Node 24. Visit http://localhost:5173. Vite proxies same-origin API requests. Alternatively use `docker compose --profile ui up -d --build` on a clean installation and visit http://127.0.0.1:8080. Use separate browser sessions for roles. Register a restaurant with pickup coordinates, a rider with geolocation permission and a customer. Use the evaluation payment button from the customer's order. Provision an administrator with `python -m scripts.admin` on a trusted host with database access.

On a storage-constrained Docker VFS host, start postgres and redis as above, then use the compact development override below. It places three processes in one application container. Never run both schedulers at once. The restart probe deliberately stops this container, creates a paid READY order through the same application services, restarts it and checks HTTP offers.

```sh
docker build -t tomato-live-api .
docker compose -f docker-compose.yml -f local.yml -f compact.yml up --no-build --no-deps -d api
python -m scripts.restart_check
```

For an enterprise certificate authority, pass `--secret id=ca,src=/etc/ssl/certs/ca-certificates.crt` to docker build. The build mounts the trust bundle temporarily.

## Architecture

See [ARCHITECTURE.md](ARCHITECTURE.md) for the full design rationale, database invariants, and walkthrough answers (double-assignment prevention, timeout handling, and location scaling).

```mermaid
flowchart LR
  Browser -->|HTTPS + bearer| API[FastAPI]
  Provider -->|Signed bytes| API
  API --> DB[(PostgreSQL)]
  API -->|GEO + heartbeat| Redis[(Redis)]
  Beat[Celery Beat] --> Redis
  Redis --> Worker[Celery threads]
  Worker -->|Outbox and row locks| DB
  Worker -->|Jobs and Pub/Sub| Redis
  Redis -->|Invalidations| API
  API -->|SSE snapshots| Browser
  API -->|Scoped support tools| OpenAI
```

```mermaid
erDiagram
 USERS ||--o{ REFRESH_TOKENS : rotates
 USERS ||--o| CUSTOMER : is
 USERS ||--o| RESTAURANT : is
 USERS ||--o| RIDER : is
 CUSTOMER ||--o{ ORDERS : places
 RESTAURANT ||--o{ ORDERS : prepares
 ORDERS ||--o{ ORDER_ITEMS : contains
 ORDERS ||--|| IDEMPOTENCY_KEYS : replays
 ORDERS ||--o| PAYMENTS : settles
 ORDERS ||--o{ PAYMENT_WEBHOOK_EVENTS : verifies
 ORDERS ||--o{ ORDER_STATUS_HISTORY : records
 ORDERS ||--o{ DISPATCH_OFFERS : generates
 RIDER ||--o{ DISPATCH_OFFERS : receives
 ORDERS ||--o| RIDER_ASSIGNMENTS : reserves
 RIDER ||--o{ RIDER_ASSIGNMENTS : carries
 ORDERS ||--o{ OUTBOX_EVENTS : emits
 ORDERS ||--o{ DISPATCH_ATTEMPTS : retries
 ORDERS ||--o{ DELIVERY_DELAY_EVENTS : explains
 ORDERS ||--o{ SUPPORT_QUERIES : answers
 ORDERS ||--o{ AUDIT_LOGS : audits
```

```mermaid
sequenceDiagram
 participant Kitchen
 participant API
 participant DB
 participant Worker
 participant Rider
 Kitchen->>API: READY
 API->>DB: Lock order, commit READY + history + outbox
 API-->>Kitchen: READY
 Worker->>DB: Claim due rows FOR UPDATE SKIP LOCKED
 Worker->>Worker: Publish Redis job, GEOSEARCH, check TTL and capacity
 Worker->>DB: Lock order and create one 30 second offer
 Rider->>API: Poll offers
 alt Accept
 Rider->>API: Accept
 API->>DB: Lock order, rider, offer and check wall clock
 API->>DB: Commit assignment, capacity, audit and outbox
 else Expire or reject
 Worker->>DB: Record outcome and enqueue redispatch
 end
```

### Evaluation map

| Area | Implementation and checks |
|---|---|
| M1 | app/auth.py and app/main.py implement Argon2, HS256 access JWTs, single-use refresh JWTs, resource checks, request IDs, IP-based sliding windows and error envelopes. |
| M2 | app/orders.py and migrations/versions/initial.py implement atomic orders, idempotency, state history and payment gates. |
| M3 | app/location.py uses Redis Lua for atomic time, GEO, latest position and 60-second expiry. |
| M4 | app/worker.py and app/riders.py implement delayed offers, recovery and transactional acceptance. |
| M5 | app/tracking.py and app/location.py implement authenticated SSE, resynchronization and heuristic ETA. |
| M6 | app/orders.py and scripts/mock_payment_provider.py verify and generate signed payment events. |
| M7 | app/support.py provides eight read-only tools, delay rules, OpenAI and deterministic fallback. |
| G1 | tests/test_live.py and tests/test_security.py run against a real API, PostgreSQL and Redis. |
| G2 | scripts/simulator.py and load_tests/locustfile.py exercise HTTP dispatch and tracking. |

### State and concurrency

PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED. Customer, owning restaurant or admin can cancel before pickup. Verified PAID is required for restaurant acceptance. Assignment leaves the order READY. Only its assigned rider can pick up or deliver. Terminal orders reject further changes. A released assignment stays in history, and no terminal snapshot includes live coordinates.

Order creation takes a transaction-scoped PostgreSQL advisory lock on customer and key. The unique customer, endpoint and key tuple stores the normalized request hash, HTTP 201 and original JSON in the order transaction. Replay returns that snapshot even after later updates. Conflicting reuse returns 409. Payments use a separate unique event ID and one payment per order.

Order mutations take the order lock first, then rider and offer locks when needed. The guarded acceptance update checks clock_timestamp() after contention. A single assignment primary key per order, partial unique pending-offer index, capacity check and guarded release prevent double booking. Repeated successful acceptance returns the order. Redis TTL is required for selection and acceptance. Ping timestamps detect older updates. Redis GEO supports latitudes within ±85.05112878 degrees.

Publishing holds row locks until broker acknowledgement and commit. A crash can duplicate work. The consumer rechecks state under lock. Beat polls the outbox every half second and sweeps overdue offers and stranded orders every three seconds. A countdown job also handles each expiration. Dispatch expands the radius geometrically, skips riders tried this cycle and backs off 3–30 seconds between empty cycles. Delivery is at least once. Monitor broker and worker health separately from API readiness.

## HTTP contract

See [the runnable transaction](docs/example.sh) for a complete workflow. All money is positive integer minor units in one deployment currency. Send JSON and Authorization Bearer access JWTs except on registration, login, refresh, logout, public evaluation bootstrap and signed webhooks. Registration accepts email, password of 10–128 characters, and CUSTOMER, RIDER or RESTAURANT. Restaurants require location. POST /api/auth/login returns access_token and refresh_token. POST /api/auth/refresh or /logout under the same prefix takes refresh_token. Logout revokes refresh access, existing access tokens expire normally.

```json
{"riders":100,"restaurants":10,"customers":200,"near":{"lat":16.3067,"lng":80.4365},"rider_capacity":2}
```

POST /api/eval/actors returns exactly the requested arrays. Example shape with abbreviated values and one actor per role

```json
{"riders":[{"id":"uuid","token":"jwt","capacity":2}],"restaurants":[{"id":"uuid","token":"jwt"}],"customers":[{"id":"uuid","token":"jwt"}]}
```

| Method and path | Body or response |
|---|---|
| POST /api/orders | Require Idempotency-Key. Example below. |
| GET /api/orders/{id} | Includes id, status, total, payment_status, assignment, location and ETA. |
| POST /api/orders/{id}/status | `{"status":"ACCEPTED"}` or next legal state. |
| POST /api/riders/{id}/location | `{"lat":16.3067,"lng":80.4365}` with optional timestamp, speed, heading and accuracy. |
| GET /api/riders/{id}/offers | `{"offers":[{"offer_id":"uuid","order_id":"uuid","distance_km":0.2,"expires_at":"UTC timestamp"}]}` |
| POST /api/riders/{id}/offers/{offerId}/accept | No body. Returns assigned order. Substitute reject to decline. |
| GET /api/orders/{id}/track | Owner-only text/event-stream. |
| POST /api/payments/webhook | Signed raw event shown below. |
| POST /api/support/ask | `{"order_id":"uuid","question":"Where is my order?"}` |

```json
{"restaurant_id":"uuid","delivery":{"lat":16.31,"lng":80.44},"items":[{"name":"Lunch","quantity":1,"price":499}]}
```

Supply total alone or the sum of line items. The creation response includes `{"id":"uuid","status":"PLACED","total":499}`. Aliases include restaurantId, delivery_location, dropoff, delivery_lat/delivery_lng, pickup_location, pickupLat/pickupLng, qty and unit_price. Pickup defaults to the restaurant coordinates.

```json
{"id":"evt1","type":"payment.succeeded","data":{"order_id":"uuid","amount":499}}
```

Sign exact transmitted bytes with `hmac.new(secret.encode(), str(ts).encode()+b"."+raw, "sha256").hexdigest()`. Send X-Signature as `t=<unix seconds>,v1=<hex>` within ±300 seconds. Authentic byte-identical retries return HTTP 200 with duplicate true. Altered event reuse or mismatched amounts return 409. Send a fresh timestamp and signature for delayed retries.

```sh
curl -N -H "Authorization: Bearer $TOKEN" "http://localhost:8000/api/orders/$ID/track"
```

Subscribe before taking a snapshot. Redis messages invalidate local state. The generator rereads authoritative data on notifications and every five seconds. Clients reconnect and receive a fresh snapshot. Intermediate events can coalesce. The server uses transport backpressure without an application event queue. ETA sums Haversine legs at 25 km/h with road factor 1.3 and 60 seconds per stop, including earlier ready assignments. Missing location yields null.

Support requests bind all model calls to the supplied owned order. The model requests get_order_details, get_order_status, get_payment_status, get_rider_location, get_order_eta, get_dispatch_history, get_delay_reason or get_order_timeline. Every invocation checks ownership. The second call receives tool results. Missing credentials or model errors return mode deterministic. Reasons cover pending payment, restaurant acceptance after 5 minutes, preparation after 20 minutes, failed dispatch, expiry, offline heartbeat, pickup after 15 minutes or delivery after 30 minutes. These are operational signals. Model prose is not independently verified.

## Operations and deployment

See .env.example for settings. scripts/setup.sh generates POSTGRES_PASSWORD, DATABASE_URL, REDIS_URL, JWT_SECRET_KEY and PAYMENT_WEBHOOK_SECRET. Compose overrides internal service addresses. Configure OPENAI_API_KEY and OPENAI_MODEL together if enabling external support. ENABLE_BATCHING adds a compatibility heuristic for pickup distance, destination direction, detour and elapsed time. DETOUR_KM defaults to 3. Capacity is always enforced. ENABLE_SURGE adds a bounded utilization penalty in high-demand zones (ZONE_DEGREES defaults to 0.05) without changing totals. Nearest eligible wins by default. ENABLE_RATE_LIMITING enables separate Redis windows for auth, orders, support, location and general traffic. Use trusted proxy configuration to preserve client IPs.

Deploy on a persistent Linux VM such as an EC2 instance with Docker Compose and a DNS name. Use a clean environment, private volumes, encrypted storage, a secret manager and APP_ENV=production. Disable evaluation and use independent random secrets. Run `docker compose --profile ui up -d --build`. Only expose TCP 443 and ACME validation through a host TLS proxy such as Caddy. Replace the example hostname with your domain.

```text
delivery.example.org {
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1
    }
}
```

Keep Redis, PostgreSQL and metrics private. Use same-origin clients, disable proxy buffering and set idle timeout above heartbeat cadence. The local.yml override publishes data services to loopback for tests only. For dedicated challenge evaluation set APP_ENV=evaluation, ENABLE_EVAL_HOOKS=true and PAYMENT_WEBHOOK_SECRET=whsec_aiopen_r2_test from evaluation.env. Isolate that deployment and retire it afterward.

Back up PostgreSQL with encrypted pg_dump archives and point-in-time recovery, test restores in staging and run Alembic before rollout. Use additive migrations, then retire old columns after rollout. The initial migration is forward only. Restore a verified snapshot for rollback. Redis uses AOF. Restore service and require fresh pings before reenabling dispatch. Sweep READY orders after failures. Rotate JWT keys across all processes together and force reauthentication. Coordinate payment key changes with the provider. Scale API and threaded workers horizontally, keep one Beat scheduler, budget PostgreSQL connections and monitor queue depth and P95 dispatch latency. Archive published outbox and audit rows and prune stale GEO entries as volume grows.

## Evidence and limits

| Executed scenario | Delivered | Seconds | Mean READY to acceptance | Errors | Duplicate assignments / capacity violations |
|---|---:|---:|---:|---:|---:|
| [Host processes](docs/host-run.json) | 300/300 | 63.36 | 2.11 s | 0/6944 | 0 / 0 |
| [Compact Docker](docs/docker-run.json) | 300/300 | 66.93 | 2.23 s | 0/7040 | 0 / 0 |

Both used 100 riders, capacity two, ten restaurants and a 120-second budget. Each recorded five expirations and twelve additional offers. Docker tracking averaged 145 ms across only four samples. The simulator uses synthetic pickup coordinates and accelerated delivery times. HTTP counters exclude streaming requests. The database checks cover duplicate assignments and final capacity consistency. The 13-test suite passed in 38.49 s. The compact restart probe passed. A two-user 15-second Locust smoke run recorded 113 requests and zero failures. These are local results.

The standalone frontend build, Ruff, mypy, npm audit and Compose configuration checks passed. The standard multi-container rollout, frontend image, remote CI, live paid OpenAI calls, public HTTPS hosting and sustained production load remain unverified. API readiness probes PostgreSQL and Redis only. The UI uses in-memory sessions. The evaluation pricing model accepts customer-provided totals and pickup overrides. Replace these with a trusted menu, restaurant onboarding and provider reconciliation before commercial use. There is no refund service or road routing provider. Batching and surge are heuristics. Dashboard scans and Redis GEO retention need tuning at scale.

## Publish

After authenticating GitHub CLI with repository creation rights, run from the repository root.

```sh
gh repo create tomato-live --public --source=. --remote=origin --push
gh repo view --json url,createdAt
```

## Render and Vercel evaluation deployment

Use [Render Blueprints](https://dashboard.render.com/blueprints/new?repo=https://github.com/Sritheeagle/tomato-live) with render.yaml from main. Review the free web service, PostgreSQL and Key Value plans before applying. The web service runs migrations and supervises one API, Celery worker and Beat scheduler. Keep exactly one instance. Free services may sleep, databases expire and Redis data can be lost on restart. Use synthetic data only. Public evaluation mode allows actor creation and test payments.

Import the GitHub repository into Vercel with root directory frontend, Node 24 and Vite. Set VITE_API_URL to the actual Render HTTPS origin before building. Set FRONTEND_ORIGIN on the Render web service to the exact Vercel production origin. Both values should omit paths and trailing slashes. Changing VITE_API_URL requires rebuilding the frontend. Use the Render origin for automated API grading and append /docs for Swagger. Verify the Vercel sign-in and registration flows after the backend redeploys.

## Test Logins (Evaluation Deployment)

These throwaway evaluation accounts were created and verified against https://tomato-live.vercel.app (backed by https://tomato-live-api.onrender.com):

| Role | Email | Password | Notes |
|---|---|---|---|
| Customer | `e2e-cust-20261221e@example.com` | `E2eTestPass!23` | Has sample paid order `#970fc465` (`READY`) |
| Restaurant | `e2e-shop-20261221e@example.com` | `E2eTestPass!23` | `E2E Spice Kitchen` (`16.3067`, `80.4365`) |
| Rider | `e2e-rider-20261221e@example.com` | `E2eTestPass!23` | Capacity `1` |

You can also register new `CUSTOMER`, `RESTAURANT`, or `RIDER` accounts directly on https://tomato-live.vercel.app, or generate evaluation actors and JWTs programmatically via `POST https://tomato-live-api.onrender.com/api/eval/actors`. `ADMIN` accounts cannot be self-registered and are provisioned only via `python -m scripts.admin` on a trusted host with database access.

## Feature Status

| Requirement | Status | Verification |
|---|---|---|
| M1 Auth, roles, validation, consistent errors | Implemented | Verified live (`401`/`403`/`422`, `ADMIN` blocked from public signup, UI login/register) |
| M2 Order state machine & idempotent creation | Implemented | Verified live (idempotent replay, `409` conflict, unpaid gate, `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`) |
| M3 Rider locations & 60s offline detection | Implemented | Verified live (`POST /api/riders/{id}/location`, Redis Lua `GEOADD` + `EX 60`, `422` bounds) |
| M4 Async dispatch, 30s expiry & concurrency safety | Implemented | Verified live (`0.57s` outbox → Celery Beat → worker → Redis GEO → offer; repeat accept idempotent; capacity release) |
| M5 Live SSE tracking & ETA updates | Implemented | Verified live (`text/event-stream`, `order_snapshot`, owner `403`, Leaflet map UI, `eta_seconds`) |
| M6 Signed HMAC payment webhook & idempotency | Implemented | Verified live (forged `401`, expired `401`, mismatch `409`, altered event reuse `409`, duplicate `200 duplicate:true`) |
| M7 Grounded AI support & delay classification | Implemented | Verified live (`mode=deterministic`, `grounded=true`, `403` cross-account check; OpenAI tool-calling enabled when `OPENAI_API_KEY` is set) |
| G1 Integration & concurrency test suite | Implemented | `tests/test_live.py` & `tests/test_security.py` included (not re-run locally in the deployment session due to missing local Python/uv) |
| G2 Simulator & Locust load tests | Implemented | `scripts/simulator.py` & `load_tests/locustfile.py` included; prior local outputs in `docs/host-run.json` and `docs/docker-run.json` |
| Bonus: Batching, Surge & Rate limiting | Implemented | `ENABLE_BATCHING=true` active on Render; `ENABLE_RATE_LIMITING=true` active; `ENABLE_SURGE` configurable via env |

## AI Usage Log

| Date | Area | How AI Was Used |
|---|---|---|
| 2026-12-21 | Repository audit & docs | Reviewed existing backend/frontend/config files against challenge requirements, flattened directory structure, authored `ARCHITECTURE.md`, and updated `README.md` with live links, test logins, feature status, and this log. |
| 2026-12-21 | Targeted bug fixes | Updated `app/main.py` and `app/orders.py` to enforce the 128 KB webhook body limit after reading raw bytes instead of rejecting `transfer-encoding: chunked` requests globally; wrapped `python-dotenv` import in `scripts/mock_payment_provider.py` in `try/except ImportError`. |
| 2026-12-21 | Deployment & config | Updated `render.yaml` to accept an external `DATABASE_URL` (`sync: false`), set up Neon PostgreSQL 16 (`aws-us-west-2`), deployed `tomato-live-api` on Render and `frontend` on Vercel (`Node 24.x`), and configured `VITE_API_URL` and `FRONTEND_ORIGIN`. |
| 2026-12-21 | Live verification | Ran a 43-check Node.js E2E API verification script against Render (`43/43` passed, `0.57s` dispatch latency) and executed a 5-step browser E2E walkthrough across auth, Restaurant, Rider, and Customer dashboards on Vercel (`0` console errors, `0` failed API calls). |

*Note: All live API responses, URLs, and verification numbers above reflect checks actually executed against the deployed services. OpenAI live API calls and local `pytest`/Locust/simulator suites were not executed during the deployment session.*
