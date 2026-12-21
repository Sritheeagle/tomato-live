"""Recovery probe for the compact, disposable evaluation stack."""

import subprocess
import time
from uuid import uuid4

import httpx

from app.auth import Actors, actors
from app.core import cfg, db, run
from app.location import Point
from app.orders import Cart, Change, create, pay, status
from scripts.mock_payment_provider import signed

if __name__ == "__main__":
    assert cfg.app_env == "evaluation"
    compose = [
        "docker",
        "compose",
        "-f",
        "docker-compose.yml",
        "-f",
        "local.yml",
        "-f",
        "compact.yml",
    ]
    subprocess.run(compose + ["stop", "api"], check=True)
    try:
        p = Point(lat=-30, lng=50)
        a = actors(
            Actors(riders=1, customers=1, restaurants=1, rider_capacity=1, near=p)
        )
        t, c, r = (a[k][0] for k in ["restaurants", "customers", "riders"])
        o = create(
            Cart(restaurant_id=t["id"], total=499, delivery=p),
            dict(id=c["id"], role="CUSTOMER"),
            str(uuid4()),
        )
        i = o["id"]
        data = signed(i, 499)
        pay(data["content"], data["headers"]["X-Signature"])
        for s in ["ACCEPTED", "READY"]:
            status(i, Change(status=s), dict(role="RESTAURANT", id=t["id"]))
        with db.connect() as conn:
            assert (
                run(
                    conn,
                    "select count(*) from outbox_events where order_id=:i and kind='dispatch' and published is null",
                    i=i,
                ).scalar()
                == 1
            )
    finally:
        subprocess.run(compose + ["start", "api"], check=True)
    with httpx.Client(base_url="http://127.0.0.1:8000/api/") as client:
        for _ in range(35):
            time.sleep(1)
            try:
                offers = (
                    client.get(
                        "riders/" + r["id"] + "/offers",
                        headers={"Authorization": "Bearer " + r["token"]},
                    )
                    .raise_for_status()
                    .json()["offers"]
                )
            except httpx.HTTPError:
                continue
            if offers:
                assert len(offers) == 1 and offers[0]["order_id"] == i
                client.post(
                    "orders/" + i + "/cancel",
                    headers={"Authorization": "Bearer " + c["token"]},
                ).raise_for_status()
                print("Pending event recovered and one offer observed")
                break
        else:
            raise RuntimeError("Recovery timeout")
