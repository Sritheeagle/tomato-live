import json
import logging
import time
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from redis.exceptions import RedisError
from sqlalchemy.exc import OperationalError
from starlette.exceptions import HTTPException

from . import admin, auth, orders, riders, support, tracking
from .core import cache, cfg, db, run, streams

logging.basicConfig(level=logging.INFO, format="%(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
app = FastAPI(title="Tomato Live")
for module in (auth, riders, orders, tracking, support, admin):
    app.include_router(module.router)
latency = Histogram("request_seconds", "Response headers")
errors = Counter("request_errors", "Failed responses")


def error(req, status, code):
    errors.inc()
    return JSONResponse(
        {
            "error": dict(
                code=code,
                message=code.replace("_", " ").capitalize() + ".",
                details={},
                request_id=req.state.id,
            )
        },
        status_code=status,
        headers={"Retry-After": "60"} if status == 429 else {},
    )


@app.exception_handler(HTTPException)
async def http_error(req, e):
    return error(req, e.status_code, str(e.detail))


@app.exception_handler(RequestValidationError)
async def invalid(req, e):
    return error(req, 422, "INVALID_REQUEST")


@app.middleware("http")
async def middleware(req: Request, call_next):
    req.state.id = str(uuid.uuid4())
    start = time.monotonic()
    path = req.url.path
    try:
        if int(req.headers.get("content-length", "0")) > 131072:
            return error(req, 413, "BODY_TOO_LARGE")
        if (
            cfg.enable_rate_limiting
            and path.startswith("/api/")
            and path != "/api/payments/webhook"
        ):
            group, n = next(
                (
                    (k, n)
                    for k, n in [
                        ("auth", 40),
                        ("support", 60),
                        ("location", 18000),
                        ("orders", 20000),
                    ]
                    if k in path
                ),
                ("general", 50000),
            )
            count = await streams.eval(
                "local t=redis.call('time');local now=t[1]*1000000+t[2];redis.call('zremrangebyscore',KEYS[1],0,now-60000000);local count=redis.call('zcard',KEYS[1]);if count<tonumber(ARGV[2]) then redis.call('zadd',KEYS[1],now,ARGV[1]);redis.call('expire',KEYS[1],60) end;return count+1",
                1,
                f"window:{group}:{req.client.host if req.client else 'local'}",
                req.state.id,
                n,
            )
            if count > n:
                return error(req, 429, "RATE_LIMIT")
        result = await call_next(req)
    except (RedisError, OperationalError) as e:
        logging.warning(
            json.dumps(
                dict(
                    request_id=req.state.id,
                    path=path,
                    exception=type(e).__name__,
                )
            )
        )
        result = error(req, 503, "SERVICE_UNAVAILABLE")
    except Exception as e:
        logging.error(
            json.dumps(dict(request_id=req.state.id, exception=type(e).__name__))
        )
        result = error(req, 500, "INTERNAL_ERROR")
    result.headers["X-Request-ID"] = req.state.id
    elapsed = time.monotonic() - start
    latency.observe(elapsed)
    logging.info(
        json.dumps(
            dict(
                request_id=req.state.id,
                latency_ms=elapsed * 1000,
                status=result.status_code,
            )
        )
    )
    return result


@app.get("/")
def root():
    return {
        "service": "Tomato Live",
        "status": "ok",
        "docs": "/docs",
        "openapi": "/openapi.json",
        "health": "/health/ready",
        "frontend": cfg.frontend_origin or None,
    }


@app.get("/health")
@app.get("/health/live")
def health():
    return {"live": True}


@app.get("/health/ready")
def ready():
    with db.connect() as c:
        run(c, "select id from orders limit 1")
    return {"ready": cache.ping()}


@app.get("/metrics")
def metrics():
    admin.collect()
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


if cfg.frontend_origin:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[cfg.frontend_origin.rstrip("/")],
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
    )
