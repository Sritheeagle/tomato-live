import os
import random
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx

from app.core import cache, db, run
from app.worker import dispatch
from scripts.mock_payment_provider import signed

client = httpx.Client(
    base_url=os.getenv("API", "http://127.0.0.1:8000") + "/api/", timeout=15
)


def auth(a):
    return {"Authorization": "Bearer " + a["token"]}


def call(path, a=None, b=None, code=200, **kw):
    h = kw.pop("headers", {})
    if a:
        h.update(auth(a))
    r = client.request(
        "POST" if b is not None or "content" in kw else "GET",
        path,
        headers=h,
        json=b,
        **kw,
    )
    if code:
        assert r.status_code == code, (path, r.status_code, r.text[:300])
    return r


def race(fn, n=10):
    bar = threading.Barrier(n)

    def start(k):
        bar.wait()
        return fn(k)

    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(start, range(n)))


def setup(n=1, capacity=1):
    p = dict(lat=random.uniform(-60, 60), lng=random.uniform(-160, 160))
    a = call(
        "eval/actors",
        b=dict(near=p, riders=n, rider_capacity=capacity, restaurants=1, customers=2),
    ).json()
    return a["customers"], a["restaurants"][0], a["riders"], p


def rider(r):
    return "riders/" + r["id"]


def offers(r):
    return call(rider(r) + "/offers", r).json()["offers"]


def wait(r, n=1):
    for _ in range(120):
        a = offers(r)
        if len(a) >= n:
            return a
        time.sleep(0.1)
    raise AssertionError("no offer")


def action(r, f):
    return rider(r) + "/offers/" + f["offer_id"] + "/accept"


def ready(c, t, p, check=False):
    b = dict(restaurant_id=t["id"], total=499, delivery=p, pickup=p)
    h = {"Idempotency-Key": str(uuid.uuid4())}

    def post(_):
        return call("orders", c, b, 201, headers=h.copy()).json()["id"]

    ids = race(post, 16) if check else [post(0)]
    assert len(set(ids)) == 1
    i = ids[0]
    assert post(0) == i
    path = "orders/" + i
    if check:
        call("orders", c, {**b, "total": 500}, 409, headers=h.copy())
        call(path + "/status", t, dict(status="ACCEPTED"), 409)
        call(path + "/status", t, dict(status="READY"), 409)
        call(path + "/status", c, dict(status="READY"), 403)
        for kwargs, code in [
            (signed(i, 500), 409),
            (signed(i, 499, t=int(time.time()) - 400), 401),
            ({"content": b"{}", "headers": {"X-Signature": "t=1,v1=x"}}, 401),
        ]:
            call("payments/webhook", code=code, **kwargs)
    data = signed(i, 499)

    def pay(_):
        return call("payments/webhook", **data).json()["duplicate"]

    if check:
        assert race(pay).count(False) == 1
    else:
        pay(0)
    for s in ["ACCEPTED", "READY"]:
        call(path + "/status", t, dict(status=s))
    with db.connect() as conn:
        assert (
            run(conn, "select count(*) from payments where order_id=:i", i=i).scalar()
            == 1
        )
        assert (
            run(
                conn,
                "select count(*) from orders where customer_id=:i and id=:o",
                i=c["id"],
                o=i,
            ).scalar()
            == 1
        )
    return i


def invariant():
    with db.connect() as c:
        assert not run(
            c, "select order_id from rider_assignments group by 1 having count(*)>1"
        ).first()
        assert not run(
            c,
            "select id from riders r where active_orders>capacity or active_orders<>(select count(*) from rider_assignments where rider_id=r.id and released_at is null)",
        ).first()


def test_workflow():
    (c, x), t, (r,), p = setup()
    call("orders", code=401)
    call(rider(r) + "/location", r, dict(lat=91, lng=0), 422)
    call(rider(r) + "/location", r, p)
    i = ready(c, t, p, True)
    path = "orders/" + i
    call(path + "/track", x, code=403)
    call(path, x, code=403)
    race(lambda _: dispatch(i))
    (f,) = wait(r)
    assert all(
        a.json()["assigned_rider_id"] == r["id"]
        for a in race(lambda _: call(action(r, f), r, {}))
    )
    assert call(rider(r), r).json()["active_orders"] == 1
    import json

    with client.stream("GET", path + "/track", headers=auth(c)) as stream:
        lines = stream.iter_lines()

        def event(k):
            for line in lines:
                if line == "event: " + k:
                    return json.loads(next(lines)[6:])

        before = event("order_snapshot")
        call(rider(r) + "/location", r, {**p, "lat": p["lat"] + 0.01})
        assert event("location_update")["eta_seconds"] != before["eta_seconds"]
    call(path + "/status", r, dict(status="PICKED_UP"))
    q = dict(order_id=i, question="Where is my order?")
    call("support/ask", x, q, 403)
    assert call("support/ask", c, q).json()["status"] == "PICKED_UP"
    call(path + "/status", r, dict(status="DELIVERED"))
    call(path + "/status", r, dict(status="DELIVERED"), 409)
    assert not call(rider(r), r).json()["active_orders"]
    assert not call(path, c).json()["location"]
    invariant()


def test_capacity():
    (c, _), t, (r,), p = setup()
    ids = [ready(c, t, p) for _ in range(4)]
    fs = wait(r, 4)
    result = race(lambda k: call(action(r, fs[k]), r, {}, None).status_code, 4)
    assert sorted(result) == [200, 409, 409, 409]
    for i in ids:
        call("orders/" + i + "/cancel", c, {})
    invariant()


def test_cancel():
    (c, _), t, (r,), p = setup()
    i = ready(c, t, p)
    f = wait(r)[0]
    codes = race(
        lambda k: (
            call(action(r, f), r, {}, None).status_code
            if k
            else call("orders/" + i + "/cancel", c, {}).status_code
        ),
        2,
    )
    assert codes[1] in [200, 409]
    invariant()


def test_expire():
    (c, _), t, (r, x, z), p = setup(3)
    for k, a in enumerate([z, r, x]):
        call(rider(a) + "/location", a, {**p, "lat": p["lat"] + 0.001 * k})
    cache.delete("loc:" + z["id"])
    i = ready(c, t, p)
    f = wait(r)[0]
    time.sleep(30.1)
    call(action(r, f), r, {}, 409)
    assert wait(x)[0]["order_id"] == i
    call("orders/" + i + "/cancel", c, {})
    invariant()
