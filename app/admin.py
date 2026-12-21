from collections import Counter

from fastapi import APIRouter
from prometheus_client import Gauge

from .auth import User, allow
from .core import cache, cfg, db, one, rows, run
from .location import snapshot
from .support import evidence
from .worker import pressure

router = APIRouter(prefix="/api/admin")


def fleet(c):
    riders = rows(c, "select * from riders")
    if riders:
        import json

        for r, s in zip(riders, cache.mget(["loc:" + r["id"] for r in riders])):
            r["location"] = json.loads(s) if s else None
    return riders


@router.get("/riders")
def riders(u: User):
    allow(u, "ADMIN")
    with db.connect() as c:
        return fleet(c)


def delays(c):
    result = []
    for o in rows(
        c, "select * from orders where status not in ('DELIVERED','CANCELLED')"
    ):
        _, reason = evidence(c, snapshot(c, o))
        if reason != "NONE":
            result.append(
                dict(id=o["id"], status=o["status"], total=o["total"], reason=reason)
            )
    return result


@router.get("/delays")
def delayed(u: User):
    allow(u, "ADMIN")
    with db.begin() as c:
        return delays(c)


def stats(c):
    a = one(
        c,
        """select count(*) total_orders,count(*) filter(where status not in ('CANCELLED','DELIVERED')) active_orders,count(*) filter(where status='CANCELLED') cancelled,count(*) filter(where status='DELIVERED') delivered,count(*) filter(where status='READY' and assigned_rider_id is null) waiting from orders""",
    )
    a.update(
        one(
            c,
            """select avg(t) avg_dispatch_seconds,percentile_cont(.95) within group(order by t) p95_dispatch_seconds from (select extract(epoch from (a.created_at-o.ready_at)) t from rider_assignments a join orders o on o.id=a.order_id) x""",
        )
    )
    a.update(
        one(
            c,
            "select count(*) filter(where status='EXPIRED') expired_offers,avg((status='ACCEPTED')::int) acceptance_rate from dispatch_offers",
        )
    )
    a.update(
        one(
            c,
            "select count(*) riders,sum(active_orders) active_assignments,sum(active_orders)::float/nullif(sum(capacity),0) utilization from riders",
        )
    )
    a.update(
        queue_backlog=cache.llen("celery"),
        outbox_backlog=run(
            c, "select count(*) from outbox_events where published is null"
        ).scalar(),
        online=cache.zcount(
            "seen", "(" + str(cache.time()[0] + cache.time()[1] / 1e6 - 60), "+inf"
        ),
    )
    a["offline"] = max(0, a["riders"] - a["online"])
    for k in ["bad_signature", "outbox_errors", "ai_failures", "pings"]:
        a[k] = int(cache.get(k) or 0)
    return a


@router.get("/dashboard")
@router.get("/dispatch/metrics")
def dashboard(u: User):
    allow(u, "ADMIN")
    with db.begin() as c:
        a = stats(c)
        d = delays(c)
        a.update(
            available=sum(
                bool(
                    r["location"]
                    and r["available"]
                    and r["active_orders"] < r["capacity"]
                )
                for r in fleet(c)
            ),
            delayed=len(d),
            reasons=Counter(r["reason"] for r in d),
        )
        if cfg.enable_surge:
            a["zones"] = [
                dict(**o, pressure=pressure(c, o))
                for o in rows(
                    c,
                    "select distinct on (floor(pickup_lat/:z),floor(pickup_lng/:z)) pickup_lat,pickup_lng from orders where status='READY' and assigned_rider_id is null",
                    z=cfg.zone_degrees,
                )
            ]
        return a


gauges: dict[str, Gauge] = {}


def collect():
    with db.connect() as c:
        for k, v in stats(c).items():
            if k not in gauges:
                gauges[k] = Gauge("tomato_" + k, k)
            gauges[k].set(float(v or 0))
