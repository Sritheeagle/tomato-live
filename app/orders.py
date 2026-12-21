import hashlib
import hmac
import json
import re
import time
from typing import Literal

from fastapi import APIRouter, Header, Request
from fastapi.encoders import jsonable_encoder
from pydantic import AliasChoices, BaseModel, Field, ValidationError, model_validator

from .auth import User, access, allow
from .core import cache, cfg, db, emit, one, order, require, rows, run
from .location import Point, snapshot

router = APIRouter(prefix="/api")


class Item(BaseModel):
    name: str = Field(
        "Item",
        max_length=120,
        validation_alias=AliasChoices("name", "item_name", "id", "item_id"),
    )
    price: int = Field(
        ge=0,
        le=10**10,
        strict=True,
        validation_alias=AliasChoices("price", "unit_price", "unitPrice", "amount"),
    )
    quantity: int = Field(
        1, gt=0, le=1000, validation_alias=AliasChoices("quantity", "qty")
    )


class Cart(BaseModel):
    restaurant_id: str = Field(
        validation_alias=AliasChoices("restaurant_id", "restaurantId", "restaurant")
    )
    delivery: Point = Field(
        validation_alias=AliasChoices(
            "delivery",
            "delivery_location",
            "deliveryLocation",
            "dropoff",
            "delivery_coordinates",
        )
    )
    pickup: Point | None = Field(
        None,
        validation_alias=AliasChoices(
            "pickup", "pickup_location", "pickupLocation", "pickup_coordinates"
        ),
    )
    items: list[Item] = Field(default_factory=list, max_length=100)
    total: int | None = Field(
        None,
        gt=0,
        le=10**15,
        strict=True,
        validation_alias=AliasChoices("total", "amount", "total_amount"),
    )

    @model_validator(mode="before")
    @classmethod
    def flat(cls, b):
        if isinstance(b, dict):
            for k in ["pickup", "delivery", "dropoff"]:
                if k + "_lat" in b or k + "Lat" in b:
                    b[k] = dict(
                        lat=b.get(k + "_lat", b.get(k + "Lat")),
                        lng=b.get(k + "_lng", b.get(k + "Lng")),
                    )
        return b


def history(c, o, actor):
    run(c, "insert into order_status_history(order_id,status) values(:id,:status)", **o)
    emit(
        c,
        o["id"],
        "order_delivered" if o["status"] == "DELIVERED" else "status_update",
        actor,
    )
    if o["status"] == "READY":
        emit(c, o["id"], "dispatch", actor)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def place(c, b, i, key):
    total = sum(x.price * x.quantity for x in b.items) if b.items else b.total
    require(total and b.total in (None, total), "INVALID_TOTAL", 422)
    fp = digest(json.dumps(b.model_dump(), sort_keys=True).encode())
    run(c, "select pg_advisory_xact_lock(hashtextextended(:k,0))", k=i + key)
    prev = one(
        c,
        "select * from idempotency_keys where customer_id=:i and endpoint='orders' and key=:k",
        i=i,
        k=key,
    )
    if prev:
        require(prev["fingerprint"] == fp, "KEY_REUSED")
        return prev["response"]
    r = one(c, "select * from restaurants where id=:i", i=b.restaurant_id)
    require(r, "UNKNOWN_RESTAURANT", 404)
    p = b.pickup or Point(**r)
    require(abs(p.lat) <= 85.05112878, "OUTSIDE_GEO_RANGE", 422)
    o = one(
        c,
        "insert into orders(customer_id,restaurant_id,total,pickup_lat,pickup_lng,delivery_lat,delivery_lng) values(:i,:r,:t,:a,:b,:x,:y) returning *",
        i=i,
        r=b.restaurant_id,
        t=total,
        a=p.lat,
        b=p.lng,
        x=b.delivery.lat,
        y=b.delivery.lng,
    )
    for item in b.items:
        run(
            c,
            "insert into order_items values(:i,:name,:quantity,:price)",
            i=o["id"],
            **item.model_dump(),
        )
    history(c, o, i)
    response = jsonable_encoder(o)
    run(
        c,
        "insert into idempotency_keys values(:i,'orders',:k,:f,:o,201,cast(:s as jsonb),now())",
        i=i,
        k=key,
        f=fp,
        o=o["id"],
        s=json.dumps(response),
    )
    return response


@router.post("/orders", status_code=201)
def create(
    b: Cart, u: User, idempotency_key: str = Header(min_length=1, max_length=200)
):
    allow(u, "CUSTOMER")
    with db.begin() as c:
        return place(c, b, u["id"], idempotency_key)


class Change(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]


def transition(c, i, u, s):
    o = order(c, i, True)
    if s == "CANCELLED":
        require(
            u["id"] in (o["customer_id"], o["restaurant_id"]) or u["role"] == "ADMIN",
            "FORBIDDEN",
            403,
        )
    elif s in ("READY", "ACCEPTED"):
        allow(u, "RESTAURANT", o["restaurant_id"])
    else:
        require(u["id"] == o["assigned_rider_id"], "FORBIDDEN", 403)
    before = {
        "ACCEPTED": ["PLACED"],
        "READY": ["ACCEPTED"],
        "PICKED_UP": ["READY"],
        "DELIVERED": ["PICKED_UP"],
        "CANCELLED": ["PLACED", "ACCEPTED", "READY"],
    }
    require(o["status"] in before[s], "ILLEGAL_TRANSITION")
    require(s == "CANCELLED" or o["payment_status"] == "PAID", "PAYMENT_REQUIRED")
    if s in ("DELIVERED", "CANCELLED"):
        r = o["assigned_rider_id"]
        if r:
            run(c, "select id from riders where id=:r for update", r=r)
            if run(
                c,
                "update rider_assignments set released_at=clock_timestamp() where order_id=:i and released_at is null returning rider_id",
                i=i,
            ).scalar():
                run(
                    c,
                    "update riders set active_orders=active_orders-1 where id=:r",
                    r=r,
                )
        run(
            c,
            "update dispatch_offers set status='CANCELLED' where order_id=:i and status='PENDING'",
            i=i,
        )
    new = one(
        c,
        f"update orders set status=:s,{s.lower()}_at=clock_timestamp(),updated_at=clock_timestamp(),version=version+1 where id=:i returning *",
        i=i,
        s=s,
    )
    history(c, new, u["id"])
    return new


@router.post("/orders/{id}/status")
def status(id: str, b: Change, u: User):
    with db.begin() as c:
        return transition(c, id, u, b.status)


@router.post("/orders/{id}/cancel")
def cancel(id: str, u: User):
    return status(id, Change(status="CANCELLED"), u)


@router.get("/orders/{id}")
def read(id: str, u: User):
    with db.connect() as c:
        o = order(c, id)
        access(u, o)
        return snapshot(c, o)


@router.get("/orders/{id}/history")
def timeline(id: str, u: User):
    with db.connect() as c:
        access(u, order(c, id))
        return rows(
            c,
            "select * from order_status_history where order_id=:i order by created_at",
            i=id,
        )


@router.get("/orders")
def listing(u: User, limit: int = 100):
    with db.connect() as c:
        return rows(
            c,
            "select * from orders where :admin or :i in (customer_id,restaurant_id,assigned_rider_id) order by created_at desc limit :n",
            admin=u["role"] == "ADMIN",
            i=u["id"],
            n=max(1, min(limit, 500)),
        )


@router.get("/restaurants")
def restaurants(u: User):
    with db.connect() as c:
        return rows(c, "select * from restaurants order by name")


@router.get("/restaurants/{id}/orders")
def incoming(id: str, u: User):
    allow(u, "RESTAURANT", id)
    return listing(u)


class Payment(BaseModel):
    order_id: str
    amount: int = Field(strict=True, gt=0)


class Event(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["payment.succeeded"]
    data: Payment


def verify(raw, s):
    m = re.fullmatch(r"t=(\d{1,12}),v1=([a-fA-F0-9]{64})", s)
    if not (
        m
        and abs(int(time.time()) - int(m[1])) <= cfg.webhook_tolerance_seconds
        and hmac.compare_digest(
            m[2].lower(),
            hmac.new(
                cfg.payment_webhook_secret.encode(),
                m[1].encode() + b"." + raw,
                "sha256",
            ).hexdigest(),
        )
    ):
        cache.incr("bad_signature")
        require(False, "INVALID_SIGNATURE", 401)
    try:
        return Event.model_validate_json(raw)
    except ValidationError:
        require(False, "INVALID_EVENT", 422)


def pay(raw, s):
    e = verify(raw, s)
    with db.begin() as c:
        i = e.data.order_id
        o = order(c, i, True)
        fp = digest(raw)
        if not run(
            c,
            "insert into payment_webhook_events(id,fingerprint,order_id) values(:e,:f,:i) on conflict do nothing returning id",
            e=e.id,
            f=fp,
            i=i,
        ).scalar():
            require(
                run(
                    c,
                    "select fingerprint from payment_webhook_events where id=:e",
                    e=e.id,
                ).scalar()
                == fp,
                "EVENT_REUSED",
            )
            return {"received": True, "duplicate": True}
        require(o["total"] == e.data.amount, "AMOUNT_MISMATCH")
        require(
            o["status"] == "PLACED" and o["payment_status"] == "UNPAID", "NOT_PAYABLE"
        )
        run(
            c,
            "insert into payments(order_id,amount) values(:i,:a)",
            i=i,
            a=e.data.amount,
        )
        run(
            c,
            "update orders set payment_status='PAID',updated_at=clock_timestamp(),version=version+1 where id=:i",
            i=i,
        )
        emit(c, i, "status_update", e.id)
    return {"received": True, "duplicate": False}


@router.post("/payments/webhook")
async def webhook(request: Request, x_signature: str = Header("")):
    from starlette.concurrency import run_in_threadpool

    raw = await request.body()
    require(len(raw) <= 131072, "BODY_TOO_LARGE", 413)
    return await run_in_threadpool(pay, raw, x_signature)


if cfg.enable_eval_hooks:

    @router.post("/demo/pay/{id}")
    def demo_payment(id: str, u: User):
        allow(u, "CUSTOMER")
        o = read(id, u)
        raw = json.dumps(
            dict(
                id="demo-" + id,
                type="payment.succeeded",
                data=dict(order_id=id, amount=o["total"]),
            )
        ).encode()
        ts = str(int(time.time()))
        signature = hmac.new(
            cfg.payment_webhook_secret.encode(), ts.encode() + b"." + raw, "sha256"
        ).hexdigest()
        return pay(raw, f"t={ts},v1={signature}")
