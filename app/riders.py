from fastapi import APIRouter
from pydantic import BaseModel

from .auth import User, allow
from .core import cache, db, emit, one, order, require, rows, run
from .location import Ping, location, ping

router = APIRouter(prefix="/api/riders/{id}")


def carrying(c, i):
    return rows(
        c,
        "select * from orders where assigned_rider_id=:i and status in ('READY','PICKED_UP')",
        i=i,
    )


@router.get("")
def profile(id: str, u: User):
    allow(u, "RIDER", id)
    with db.connect() as c:
        return dict(
            **one(c, "select * from riders where id=:i", i=id), location=location(id)
        )


@router.get("/assignments")
def assignments(id: str, u: User):
    allow(u, "RIDER", id)
    with db.connect() as c:
        return carrying(c, id)


class Availability(BaseModel):
    available: bool


@router.post("/availability")
def toggle(id: str, b: Availability, u: User):
    allow(u, "RIDER", id)
    with db.begin() as c:
        return one(
            c,
            "update riders set available=:v where id=:i returning *",
            i=id,
            v=b.available,
        )


@router.post("/location")
def update(id: str, b: Ping, u: User):
    allow(u, "RIDER", id)
    ping(id, b)
    with db.connect() as c:
        for o in carrying(c, id):
            cache.publish("track:" + o["id"], "location_update")
    return location(id)


@router.get("/offers")
def offers(id: str, u: User):
    allow(u, "RIDER", id)
    with db.connect() as c:
        return dict(
            offers=rows(
                c,
                "select id offer_id,order_id,expires_at,distance_km from dispatch_offers where rider_id=:i and status='PENDING' and expires_at>clock_timestamp() order by expires_at",
                i=id,
            )
        )


def attempt(c, i, f, s):
    run(
        c,
        "insert into dispatch_attempts(order_id,offer_id,result) values(:i,:f,:s)",
        i=i,
        f=f,
        s=s,
    )


def decide(c, r, f, accept):
    i = run(
        c, "select order_id from dispatch_offers where id=:f and rider_id=:r", f=f, r=r
    ).scalar()
    require(i, "UNKNOWN_OFFER", 404)
    o = order(c, i, True)
    rider = one(c, "select * from riders where id=:r for update", r=r)
    offer = one(c, "select * from dispatch_offers where id=:f for update", f=f)
    if accept and offer["status"] == "ACCEPTED":
        return o
    require(offer["status"] != "EXPIRED", "OFFER_EXPIRED")
    require(
        offer["status"] == "PENDING"
        and o["status"] == "READY"
        and not o["assigned_rider_id"]
        and o["payment_status"] == "PAID",
        "NOT_PENDING",
    )
    if accept:
        require(
            rider["available"]
            and rider["active_orders"] < rider["capacity"]
            and location(r),
            "RIDER_UNAVAILABLE",
        )
        from .worker import compatible

        require(compatible(c, o, rider), "ROUTE_CONFLICT")
    s = "ACCEPTED" if accept else "REJECTED"
    require(
        run(
            c,
            "update dispatch_offers set status=:s,accepted_at=case when :accepted then clock_timestamp() end where id=:f and expires_at>clock_timestamp() returning id",
            f=f,
            s=s,
            accepted=accept,
        ).scalar(),
        "OFFER_EXPIRED",
    )
    attempt(c, i, f, s)
    if not accept:
        emit(c, i, "dispatch", r)
        return {"status": s}
    run(c, "update riders set active_orders=active_orders+1 where id=:r", r=r)
    run(
        c,
        "insert into rider_assignments(order_id,rider_id,offer_id) values(:i,:r,:f)",
        i=i,
        r=r,
        f=f,
    )
    run(
        c,
        "update orders set assigned_rider_id=:r,version=version+1,updated_at=clock_timestamp() where id=:i",
        r=r,
        i=i,
    )
    emit(c, i, "rider_assigned", r)
    return order(c, i)


@router.post("/offers/{offerId}/accept")
def accept(id: str, offerId: str, u: User):
    allow(u, "RIDER", id)
    with db.begin() as c:
        return decide(c, id, offerId, True)


@router.post("/offers/{offerId}/reject")
def reject(id: str, offerId: str, u: User):
    allow(u, "RIDER", id)
    with db.begin() as c:
        return decide(c, id, offerId, False)
