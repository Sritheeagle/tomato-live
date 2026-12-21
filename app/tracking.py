import asyncio
import json

from fastapi import APIRouter
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from prometheus_client import Gauge

from .auth import User, allow
from .core import streams
from .orders import read

router = APIRouter()
active = Gauge("tracking_connections", "Active streams")


@router.get("/api/orders/{id}/track")
async def track(id: str, u: User):
    allow(u, "CUSTOMER")
    await asyncio.to_thread(read, id, u)

    async def events():
        with active.track_inprogress():
            async with streams.pubsub() as sub:
                await sub.subscribe("track:" + id)
                await sub.get_message(timeout=2)
                prev = None
                seq = 0
                while True:
                    data = await asyncio.to_thread(read, id, u)
                    terminal = data["status"] in ("DELIVERED", "CANCELLED")
                    kinds = []
                    if not prev:
                        kinds.append("order_snapshot")
                    else:
                        if data["version"] != prev["version"]:
                            kinds.append("status_update")
                        if data["assigned_rider_id"] != prev["assigned_rider_id"]:
                            kinds.append("rider_assigned")
                        if not terminal and data["location"] != prev["location"]:
                            kinds.append(
                                "location_update"
                                if data["location"]
                                else "rider_offline"
                            )
                        if data["eta_seconds"] != prev["eta_seconds"]:
                            kinds.append("eta_update")
                    if data["status"] == "DELIVERED":
                        kinds.append("order_delivered")
                    if (
                        data["status"] in ("READY", "PICKED_UP")
                        and data["assigned_rider_id"]
                        and not data["location"]
                        and (not prev or prev["location"])
                    ):
                        kinds.append("delivery_delayed")
                    for kind in kinds or ["heartbeat"]:
                        seq += 1
                        yield f"retry: 2000\nid: {data['version']}-{seq}\nevent: {kind}\ndata: {json.dumps(jsonable_encoder(data))}\n\n"
                    if terminal:
                        return
                    prev = data
                    await sub.get_message(ignore_subscribe_messages=True, timeout=5)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
