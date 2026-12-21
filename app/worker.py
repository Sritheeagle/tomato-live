import json
import logging
from datetime import datetime, timezone

from celery import Celery

from .core import cache, cfg, db, emit, order, rows, run
from .location import distance, location, point
from .riders import attempt, carrying

celery = Celery("tomato", broker=cfg.redis_url)
celery.conf.update(
    task_ignore_result=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    broker_pool_limit=4,
    broker_connection_retry_on_startup=True,
    beat_schedule={
        k: dict(task="app.worker." + k, schedule=s)
        for k, s in [("publish", 0.5), ("recover", 3)]
    },
)


def compatible(c, o, r):
    if not cfg.enable_batching or not r["active_orders"]:
        return True
    for old in carrying(c, r["id"]):
        p, q = point(old, "pickup"), point(old, "delivery")
        x, y = point(o, "pickup"), point(o, "delivery")
        detour = distance(p, x) + distance(x, q) - distance(p, q)
        if (
            distance(p, x) > cfg.detour_km
            or detour > cfg.detour_km
            or distance(q, y) > distance(x, y) + cfg.detour_km
        ):
            return False
        if (
            datetime.now(timezone.utc) - old["ready_at"]
        ).total_seconds() + detour * 187 > 1800:
            return False
    return True


def pressure(c, o):
    a, b = point(o, "pickup")
    z = cfg.zone_degrees
    demand = run(
        c,
        "select count(*) from orders where status='READY' and assigned_rider_id is null and floor(pickup_lat/:z)=floor(:a/:z) and floor(pickup_lng/:z)=floor(:b/:z)",
        a=a,
        b=b,
        z=z,
    ).scalar()
    ids = cache.geosearch("geo", longitude=b, latitude=a, radius=z * 160, unit="km")
    local = []
    for i in ids:
        p = location(i)
        if p and p["lat"] // z == a // z and p["lng"] // z == b // z:
            local.append(i)
    supply = (
        run(
            c,
            "select sum(capacity-active_orders) from riders where available and id=any(:ids)",
            ids=local,
        ).scalar()
        or 0
    )
    return demand / max(1, supply)


def choose(c, o):
    excluded = set(
        run(
            c,
            "select rider_id from dispatch_offers where order_id=:i and cycle=:n",
            i=o["id"],
            n=o["cycle"],
        ).scalars()
    )
    radius = min(cfg.dispatch_radius_km, cfg.dispatch_max_radius_km)
    surge = pressure(c, o) if cfg.enable_surge else 0
    while True:
        nearby = cache.geosearch(
            "geo",
            longitude=o["pickup_lng"],
            latitude=o["pickup_lat"],
            radius=radius,
            unit="km",
            sort="ASC",
            withdist=True,
        )
        distances = {i: d for i, d in nearby if i not in excluded}
        if distances:
            candidates = rows(
                c,
                "select r.* from riders r join users using(id) where enabled and available and active_orders<capacity and id=any(:ids)",
                ids=list(distances),
            )
            age = (datetime.now(timezone.utc) - o["ready_at"]).total_seconds()

            def score(r):
                return distances[r["id"]] + min(0.5, surge * 0.15) * r[
                    "active_orders"
                ] / r["capacity"] / (1 + age / 120)

            for r in sorted(candidates, key=score):
                if location(r["id"]) and compatible(c, o, r):
                    return r["id"], distances[r["id"]]
        if radius >= cfg.dispatch_max_radius_km:
            return None
        radius = min(radius * 2, cfg.dispatch_max_radius_km)


@celery.task
def dispatch(i):
    with db.begin() as c:
        o = order(c, i, True)
        if (
            o["status"] != "READY"
            or o["assigned_rider_id"]
            or o["payment_status"] != "PAID"
            or o["next_dispatch"] > datetime.now(timezone.utc)
        ):
            return
        if run(
            c,
            "select 1 from dispatch_offers where order_id=:i and status='PENDING'",
            i=i,
        ).scalar():
            return
        choice = choose(c, o)
        if not choice:
            delay = min(30, 3 * (1 + o["cycle"]))
            run(
                c,
                "update orders set cycle=cycle+1,next_dispatch=clock_timestamp()+:d*interval '1 second' where id=:i",
                d=delay,
                i=i,
            )
            attempt(c, i, None, "NO_RIDER")
            return
        r, d = choice
        f = run(
            c,
            """with t as (select clock_timestamp() ts)
  insert into dispatch_offers(order_id,rider_id,distance_km,attempt,cycle,created_at,expires_at)
  select :i,:r,:d,(select count(*)+1 from dispatch_offers where order_id=:i),:n,ts,ts+interval '30 seconds' from t returning id""",
            i=i,
            r=r,
            d=d,
            n=o["cycle"],
        ).scalar()
        attempt(c, i, f, "PENDING")
        logging.warning(
            json.dumps(
                dict(
                    order_id=i,
                    rider_id=r,
                    offer_id=f,
                    worker_task_id=dispatch.request.id,
                )
            )
        )
    expire.apply_async(args=[i, f], countdown=30)


@celery.task
def expire(i, f):
    with db.begin() as c:
        order(c, i, True)
        if run(
            c,
            "update dispatch_offers set status='EXPIRED' where id=:f and order_id=:i and status='PENDING' and expires_at<=clock_timestamp() returning id",
            i=i,
            f=f,
        ).scalar():
            attempt(c, i, f, "EXPIRED")
            emit(c, i, "dispatch")


@celery.task
def recover():
    with db.connect() as c:
        for f in rows(
            c,
            "select id,order_id from dispatch_offers where status='PENDING' and expires_at<=now() order by expires_at limit 200",
        ):
            expire.delay(f["order_id"], f["id"])
        for i in run(
            c,
            """select id from orders o where status='READY' and assigned_rider_id is null and next_dispatch<=now()
 and not exists(select from dispatch_offers where order_id=o.id and status='PENDING') order by next_dispatch limit 300""",
        ).scalars():
            dispatch.delay(i)


@celery.task
def publish():
    try:
        with db.begin() as c:
            events = rows(
                c,
                "select * from outbox_events where published is null and due<=now() order by due limit 500 for update skip locked",
            )
            for e in events:
                if e["kind"] == "dispatch":
                    dispatch.delay(e["order_id"])
                else:
                    cache.publish("track:" + e["order_id"], e["kind"])
            if events:
                run(
                    c,
                    "update outbox_events set published=clock_timestamp() where id=any(:ids)",
                    ids=[e["id"] for e in events],
                )
    except Exception:
        try:
            cache.incr("outbox_errors")
        finally:
            raise
