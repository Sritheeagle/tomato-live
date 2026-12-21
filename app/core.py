import redis.asyncio
from fastapi import HTTPException
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from redis import Redis
from sqlalchemy import create_engine, text


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = Field(pattern="^postgresql")
    frontend_origin: str = ""

    @field_validator("database_url", mode="before")
    @classmethod
    def postgres_driver(cls, value: str) -> str:
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value[len(prefix) :]
        return value

    redis_url: str = Field(pattern="^rediss?://")
    jwt_secret_key: str = Field(min_length=32)
    jwt_algorithm: str = Field(default="HS256", pattern="^HS256$")
    access_token_expire_minutes: int = 60
    payment_webhook_secret: str = Field(min_length=16)
    webhook_tolerance_seconds: int = 300
    enable_eval_hooks: bool = False
    app_env: str = "development"
    dispatch_radius_km: float = Field(default=5, gt=0)
    dispatch_max_radius_km: float = Field(default=15, gt=0)
    enable_rate_limiting: bool = True
    openai_api_key: str = ""
    openai_model: str = ""
    enable_batching: bool = False
    enable_surge: bool = False
    detour_km: float = 3
    zone_degrees: float = Field(default=0.05, gt=0)
    rider_offline_seconds: int = Field(default=60, ge=60, le=60)
    offer_ttl_seconds: int = Field(default=30, ge=30, le=30)
    db_pool_size: int = Field(default=6, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    redis_max_connections: int = Field(default=10, ge=2)


cfg = Config()
if cfg.app_env != "evaluation" and (
    cfg.enable_eval_hooks or cfg.payment_webhook_secret == "whsec_aiopen_r2_test"
):
    raise RuntimeError("Evaluation settings require evaluation environment")
db = create_engine(
    cfg.database_url,
    pool_pre_ping=True,
    pool_size=cfg.db_pool_size,
    max_overflow=cfg.db_max_overflow,
    pool_timeout=10,
    pool_recycle=300,
    hide_parameters=True,
)
cache = Redis.from_url(
    cfg.redis_url,
    decode_responses=True,
    socket_timeout=5,
    socket_connect_timeout=5,
    retry_on_timeout=True,
    max_connections=cfg.redis_max_connections,
)
streams = redis.asyncio.Redis.from_url(
    cfg.redis_url,
    decode_responses=True,
    socket_connect_timeout=5,
    max_connections=cfg.redis_max_connections + 8,
)


def run(c, sql, **params):
    return c.execute(text(sql), params)


def rows(c, sql, **params):
    return [dict(r) for r in run(c, sql, **params).mappings()]


def one(c, sql, **params):
    r = run(c, sql, **params).mappings().first()
    return dict(r) if r else None


def require(ok, code="CONFLICT", status=409):
    if not ok:
        raise HTTPException(status, code)


def order(c, i, lock=False):
    o = one(
        c, "select * from orders where id=:i" + (" for update" if lock else ""), i=i
    )
    require(o, "ORDER_NOT_FOUND", 404)
    return o


def emit(c, i, k, actor=None):
    run(c, "insert into outbox_events(order_id,kind) values(:i,:k)", i=i, k=k)
    run(
        c,
        "insert into audit_logs(order_id,actor,action) values(:i,:a,:k)",
        i=i,
        k=k,
        a=actor,
    )
