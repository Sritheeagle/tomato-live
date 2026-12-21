import uuid
from types import SimpleNamespace as NS

import pytest
from fastapi import HTTPException
from test_live import action, call, invariant, race, ready, rider, setup, wait

from app.auth import decode
from app.core import cache, db, run
from app.location import distance
from app.support import Question, model, names, tool


def test_rotation():
    data = dict(email=str(uuid.uuid4()) + "@test.invalid", password=str(uuid.uuid4()))
    call("auth/register", b={**data, "role": "ADMIN"}, code=422)
    c = call("auth/register", b=data).json()
    call("admin/dashboard", dict(token=c["access_token"]), code=403)
    old = dict(refresh_token=c["refresh_token"])
    fresh = call("auth/refresh", b=old).json()
    call("auth/refresh", b=old, code=401)
    new = dict(refresh_token=fresh["refresh_token"])
    call("auth/logout", b=new)
    call("auth/refresh", b=new, code=401)
    with pytest.raises(HTTPException):
        decode(c["access_token"], "refresh")
    assert call("auth/login", b=data).json()["id"] == c["id"]


def test_batch():
    (c, _), t, (r,), p = setup(capacity=2)
    ids = [ready(c, t, p) for _ in range(3)]
    fs = wait(r, 3)
    assert sorted(
        race(lambda k: call(action(r, fs[k]), r, {}, None).status_code, 3)
    ) == [200, 200, 409]
    assert call(rider(r), r).json()["active_orders"] == 2
    for i in ids:
        call("orders/" + i + "/cancel", c, {})
    invariant()


def test_support(monkeypatch):
    import json

    import openai

    (c, x), t, (r,), p = setup()
    i = ready(c, t, p)
    for n in names:
        with pytest.raises(HTTPException):
            tool(n, i, dict(id=x["id"], role="CUSTOMER"))
    f = wait(r)[0]
    cache.delete("loc:" + r["id"])
    call(action(r, f), r, {}, 409)
    call(rider(r) + "/location", r, p)
    call(action(r, f), r, {})
    cache.delete("loc:" + r["id"])
    u = dict(id=c["id"], role="CUSTOMER")
    assert tool("delay_reason", i, u) == "RIDER_OFFLINE"

    def fake(**kw):
        if "tools" in kw:
            msg = NS(
                tool_calls=[
                    NS(
                        id="one",
                        function=NS(
                            name="get_order_status",
                            arguments=json.dumps(dict(order_id=i)),
                        ),
                    )
                ]
            )
        else:
            assert json.loads(kw["messages"][-1]["content"]) == "READY"
            msg = NS(content="Ready")
        return NS(choices=[NS(message=msg)])

    monkeypatch.setattr(
        openai, "OpenAI", lambda **kw: NS(chat=NS(completions=NS(create=fake)))
    )
    assert model(Question(order_id=i, question="Status?"), u) == (
        "Ready",
        ["order_status"],
    )
    call("orders/" + i + "/cancel", c, {})


def test_distance():
    assert distance((0, 0), (0, 1)) == pytest.approx(111.195, abs=0.001)


def test_disabled():
    import os
    import subprocess
    import sys

    from app.core import Config

    assert Config(enable_eval_hooks=False).enable_eval_hooks is False
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.main import app;assert '/api/eval/actors' not in app.openapi()['paths']",
        ],
        env={**os.environ, "ENABLE_EVAL_HOOKS": "false"},
        check=True,
    )


def test_recover():
    from app.worker import recover

    (c, _), t, (r,), p = setup()
    call(rider(r) + "/availability", r, dict(available=False))
    i = ready(c, t, p)
    with db.begin() as conn:
        run(conn, "update outbox_events set published=now() where order_id=:i", i=i)
        run(conn, "update orders set next_dispatch=now() where id=:i", i=i)
    call(rider(r) + "/availability", r, dict(available=True))
    recover()
    assert wait(r)[0]["order_id"] == i
    call("orders/" + i + "/cancel", c, {})


def test_admin():
    from app.auth import create, token

    with db.begin() as conn:
        i = create(conn, "ADMIN")
    a = dict(token=token(i))
    assert "total_orders" in call("admin/dashboard", a).json()
    assert call("admin/riders", a).json()


def test_expiry_while_blocked():
    import time
    from concurrent.futures import ThreadPoolExecutor

    (c, _), t, (r,), p = setup()
    i = ready(c, t, p)
    f = wait(r)[0]
    with db.begin() as conn:
        run(
            conn,
            "update dispatch_offers set expires_at=clock_timestamp()+interval '1 second' where id=:i",
            i=f["offer_id"],
        )
    with ThreadPoolExecutor(1) as pool:
        with db.begin() as conn:
            run(conn, "select id from orders where id=:i for update", i=i)
            result = pool.submit(call, action(r, f), r, {}, 409)
            time.sleep(1.2)
        assert result.result().json()["error"]["code"] == "OFFER_EXPIRED"
    call("orders/" + i + "/cancel", c, {})
    invariant()


def test_reconnect():
    import json

    from test_live import auth, client

    (c, _), t, (r,), p = setup()
    i = ready(c, t, p)
    for status in ["READY", "CANCELLED"]:
        with client.stream("GET", "orders/" + i + "/track", headers=auth(c)) as resp:
            lines = resp.iter_lines()
            assert (
                next(x for x in lines if x.startswith("event:"))
                == "event: order_snapshot"
            )
            assert json.loads(next(lines)[6:])["status"] == status
        if status == "READY":
            call("orders/" + i + "/cancel", c, {})
