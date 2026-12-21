import time
import uuid

import gevent
from locust import HttpUser, between, task

from scripts.mock_payment_provider import signed


class Delivery(HttpUser):
    wait_time = between(1, 3)

    def on_start(self):
        self.p = dict(lat=21.3, lng=81.4)
        actors = self.client.post(
            "/api/eval/actors",
            json=dict(
                customers=1, riders=1, restaurants=1, near=self.p, rider_capacity=2
            ),
        ).json()
        self.c, self.r, self.t = [
            actors[k][0] for k in ["customers", "riders", "restaurants"]
        ]
        self.path = "/api/riders/" + self.r["id"]
        self.pinger = gevent.spawn(self.pings)

    def on_stop(self):
        self.pinger.kill()

    def auth(self, a):
        return {"Authorization": "Bearer " + a["token"]}

    def pings(self):
        while True:
            self.client.post(
                self.path + "/location",
                headers=self.auth(self.r),
                json=self.p,
                name="ping",
            )
            gevent.sleep(5)

    @task
    def journey(self):
        o = self.client.post(
            "/api/orders",
            headers={**self.auth(self.c), "Idempotency-Key": str(uuid.uuid4())},
            json=dict(restaurant_id=self.t["id"], total=499, delivery=self.p),
        ).json()
        if "id" not in o:
            return
        i = o["id"]
        url = "/api/orders/" + i
        payload = signed(i, 499)
        self.client.post(
            "/api/payments/webhook", data=payload["content"], headers=payload["headers"]
        )
        for status in ("ACCEPTED", "READY"):
            self.client.post(
                url + "/status",
                headers=self.auth(self.t),
                json=dict(status=status),
                name=status,
            )
        with self.client.get(
            url + "/track",
            headers=self.auth(self.c),
            stream=True,
            catch_response=True,
            name="snapshot",
        ) as stream:
            next(stream.iter_lines(), None)
            stream.close()
        end = time.monotonic() + 12
        while time.monotonic() < end:
            gevent.sleep(1)
            for f in (
                self.client.get(
                    self.path + "/offers", headers=self.auth(self.r), name="offers"
                )
                .json()
                .get("offers", [])
            ):
                if self.client.post(
                    self.path + "/offers/" + f["offer_id"] + "/accept",
                    headers=self.auth(self.r),
                    name="accept",
                ).ok:
                    for status in ("PICKED_UP", "DELIVERED"):
                        self.client.post(
                            "/api/orders/" + f["order_id"] + "/status",
                            headers=self.auth(self.r),
                            json=dict(status=status),
                            name=status,
                        )
            if (
                self.client.get(url, headers=self.auth(self.c), name="read")
                .json()
                .get("status")
                == "DELIVERED"
            ):
                break
