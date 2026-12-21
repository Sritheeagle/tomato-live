import argparse
import asyncio
import json
import math
import os
import statistics
import sys
import time
import uuid
from datetime import datetime

import httpx
from mock_payment_provider import signed
from sqlalchemy import create_engine, text


async def simulate(a):
    start = time.monotonic()

    def elapsed():
        return time.monotonic() - start

    requests = errors = 0
    latencies = []
    tracking = []
    created = {}
    completed = set()
    assigned = {}
    ignored = set()
    rejected = set()
    tasks = []
    async with httpx.AsyncClient(
        base_url=a.base_url + "/api/",
        timeout=25,
        limits=httpx.Limits(max_connections=48, max_keepalive_connections=40),
    ) as client:

        def headers(actor):
            return {"Authorization": "Bearer " + actor["token"]} if actor else {}

        async def api(path, actor=None, data=None, **kw):
            nonlocal requests, errors
            requests += 1
            try:
                r = await client.request(
                    "POST" if data is not None or "content" in kw else "GET",
                    path,
                    json=data,
                    headers={**headers(actor), **kw.pop("headers", {})},
                    **kw,
                )
                r.raise_for_status()
                return r.json()
            except httpx.HTTPError:
                errors += 1
                return None

        actors = await api(
            "eval/actors",
            data=dict(
                riders=a.riders,
                restaurants=a.restaurants,
                customers=a.orders,
                rider_capacity=a.capacity,
                near=dict(lat=16.3067, lng=80.4365),
            ),
        )
        if not actors:
            raise RuntimeError("Actor creation failed")

        def pos(k):
            return dict(
                lat=16.3067 + 0.002 * (k // 10) + 0.00015 * math.sin(elapsed() / 5),
                lng=80.4365 + 0.002 * (k % 10),
            )

        async def create(k):
            c = actors["customers"][k]
            t = actors["restaurants"][k % a.restaurants]
            p = pos(k % a.riders)
            o = await api(
                "orders",
                c,
                dict(
                    restaurant_id=t["id"],
                    pickup=p,
                    delivery={**p, "lng": p["lng"] + 0.003},
                    total=499,
                ),
                headers={"Idempotency-Key": str(uuid.uuid4())},
            )
            if not o:
                return
            i = o["id"]
            created[i] = c
            if not await api("payments/webhook", **signed(i, 499)):
                return
            for s in ["ACCEPTED", "READY"]:
                await api("orders/" + i + "/status", t, dict(status=s))

        async def watch(i):
            async with client.stream(
                "GET", "orders/" + i + "/track", headers=headers(created[i])
            ) as resp:
                async for line in resp.aiter_lines():
                    if line.startswith("event:"):
                        kind = line.split()[1]
                    if line.startswith("data:") and kind == "location_update":
                        tracking.append(
                            1000 * (time.time() - json.loads(line[6:])["seen"])
                        )

        async def deliver(i, r):
            await asyncio.sleep(2)
            if await api("orders/" + i + "/status", r, dict(status="PICKED_UP")):
                await asyncio.sleep(5)
                if await api("orders/" + i + "/status", r, dict(status="DELIVERED")):
                    completed.add(i)

        async def drive(k, r):
            path = "riders/" + r["id"]
            last = -10
            busy = []
            while elapsed() < a.duration and len(completed) < a.orders:
                if elapsed() - last >= 5:
                    last = elapsed()
                    await api(path + "/location", r, pos(k))
                if k == a.riders - 1 and a.riders >= 10 and elapsed() > 10:
                    return
                busy = [t for t in busy if not t.done()]
                for f in (await api(path + "/offers", r) or {}).get("offers", []):
                    i = f["order_id"]
                    if i not in created or len(busy) >= a.capacity:
                        continue
                    url = path + "/offers/" + f["offer_id"]
                    if len(ignored) < a.orders // 100:
                        ignored.add(url)
                    if url in ignored:
                        continue
                    if len(rejected) < a.orders // 40 and i not in rejected:
                        rejected.add(i)
                        await api(url + "/reject", r, {})
                        continue
                    o = await api(url + "/accept", r, {})
                    if o:
                        assigned[i] = r["id"]
                        latencies.append(
                            time.time()
                            - datetime.fromisoformat(o["ready_at"]).timestamp()
                        )
                        if len(assigned) <= 4:
                            tasks.append(asyncio.create_task(watch(i)))
                        task = asyncio.create_task(deliver(i, r))
                        busy.append(task)
                        tasks.append(task)
                await asyncio.sleep(1.5)

        drivers = [
            asyncio.create_task(drive(k, r)) for k, r in enumerate(actors["riders"])
        ]
        for k in range(0, a.orders, 20):
            await asyncio.gather(*(create(j) for j in range(k, min(a.orders, k + 20))))
            await asyncio.sleep(0.5)
        await asyncio.gather(*drivers)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    report = dict(
        seconds=round(elapsed(), 2),
        created=len(created),
        dispatched=len(assigned),
        delivered=len(completed),
        outstanding=len(created) - len(completed),
        requests=requests,
        errors=errors,
        error_rate=errors / requests,
        dispatch_seconds_mean=statistics.mean(latencies) if latencies else None,
        tracking_samples=len(tracking),
        tracking_ms_mean=statistics.mean(tracking) if tracking else None,
    )
    if os.getenv("DATABASE_URL"):
        with create_engine(os.environ["DATABASE_URL"]).connect() as c:

            def scalar(sql):
                return c.execute(text(sql), dict(ids=list(created))).scalar()

            report.update(
                duplicate_assignments=scalar(
                    "select count(*)-count(distinct order_id) from rider_assignments where order_id=any(:ids)"
                ),
                capacity_violations=scalar(
                    "select count(*) from riders r where active_orders>capacity or active_orders<>(select count(*) from rider_assignments where rider_id=r.id and released_at is null)"
                ),
                expired=scalar(
                    "select count(*) from dispatch_offers where order_id=any(:ids) and status='EXPIRED'"
                ),
                retries=scalar(
                    "select count(*) from dispatch_offers where order_id=any(:ids) and attempt>1"
                ),
            )
    print(json.dumps(report, indent=2))
    print(f"Delivered {len(completed)}/{a.orders} in {elapsed():.1f}s", file=sys.stderr)
    if (
        len(completed) != a.orders
        or report.get("duplicate_assignments")
        or report.get("capacity_violations")
    ):
        sys.exit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    for name, n in dict(
        riders=100, orders=200, restaurants=10, duration=120, capacity=2
    ).items():
        parser.add_argument("--" + name, type=int, default=n)
    asyncio.run(simulate(parser.parse_args()))
