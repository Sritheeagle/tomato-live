# Tomato Live contributor guide

Use Python 3.12 and uv.lock. Keep SQL parameterized, timestamps aware and money in integer minor units. Run Ruff format and check, mypy app and python -m pytest against disposable evaluation services. Never run evaluation traffic against production. Build the UI with npm ci and npm run build in frontend.

Preserve /api route names, actor arrays and JWTs, offer_id and order_id, uppercase statuses and id/status/total. Never bypass raw payment verification. The public test signing key belongs exclusively to evaluation.

Lock order, then rider, then offer. Read database wall time after contention. Keep capacity increments, releases, assignments and audit writes atomic. Preserve the assignment unique key, pending partial index and rider checks. Recheck Redis freshness at selection and acceptance. Never dispatch synchronously from READY. Keep the outbox retryable and the worker idempotent. Reconcile streams from authorized state. Each support tool must verify ownership. Ship schema changes in new Alembic revisions.
