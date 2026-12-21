import json
import math
import time
from datetime import datetime, timedelta, timezone

from pydantic import AliasChoices, BaseModel, Field

from .core import cache, require, run


class Point(BaseModel):
    lat: float = Field(
        ge=-90, le=90, strict=True, validation_alias=AliasChoices("lat", "latitude")
    )
    lng: float = Field(
        ge=-180,
        le=180,
        strict=True,
        validation_alias=AliasChoices("lng", "lon", "longitude"),
    )


class Ping(Point):
    timestamp: datetime | None = None
    heading: float | None = Field(None, ge=0, le=360)
    speed: float | None = Field(None, ge=0)
    accuracy: float | None = Field(None, ge=0)


def ping(i, p):
    require(abs(p.lat) <= 85.05112878, "OUTSIDE_GEO_RANGE", 422)
    stamp = p.timestamp.timestamp() if p.timestamp else 0
    require(stamp <= time.time() + 30, "INVALID_TIMESTAMP", 422)
    ok = cache.eval(
        """
 local old=redis.call('get',KEYS[1])
 local stamp=tonumber(ARGV[4])
 if old and stamp>0 and cjson.decode(old).stamp>stamp then return 0 end
 local t=redis.call('time')
 local now=t[1]+t[2]/1000000
 redis.call('incr','pings')
 redis.call('geoadd','geo',ARGV[3],ARGV[2],ARGV[1])
 redis.call('zadd','seen',now,ARGV[1])
 redis.call('set',KEYS[1],cjson.encode({lat=tonumber(ARGV[2]),lng=tonumber(ARGV[3]),seen=now,stamp=stamp}),'EX',60)
 return 1
 """,
        1,
        "loc:" + i,
        i,
        p.lat,
        p.lng,
        stamp,
    )
    require(ok, "STALE_LOCATION")


def location(i):
    s = cache.get("loc:" + i) if i else None
    return json.loads(s) if s else None


def distance(a, b):
    x, y, u, v = map(math.radians, (*a, *b))
    return 12742 * math.asin(
        math.sqrt(
            min(
                1,
                math.sin((x - u) / 2) ** 2
                + math.cos(x) * math.cos(u) * math.sin((y - v) / 2) ** 2,
            )
        )
    )


def point(o, p):
    return o[p + "_lat"], o[p + "_lng"]


def snapshot(c, o):
    now = datetime.now(timezone.utc)
    active = o["status"] in ("READY", "PICKED_UP")
    loc = location(o["assigned_rider_id"]) if active else None
    eta = None
    if loc:
        stops = [(loc["lat"], loc["lng"])]
        for other in run(
            c,
            "select * from orders where assigned_rider_id=:r and status in ('READY','PICKED_UP') and ready_at<:t order by ready_at",
            r=o["assigned_rider_id"],
            t=o["ready_at"],
        ).mappings():
            if other["status"] == "READY":
                stops.append(point(other, "pickup"))
            stops.append(point(other, "delivery"))
        if o["status"] == "READY":
            stops.append(point(o, "pickup"))
        stops.append(point(o, "delivery"))
        eta = sum(
            round(60 + distance(a, b) * 1.3 * 3600 / 25)
            for a, b in zip(stops, stops[1:])
        )
    return {
        **o,
        "order_id": o["id"],
        "location": loc,
        **(loc or {}),
        "eta_seconds": eta,
        "estimated_delivery_at": now + timedelta(seconds=eta) if eta else None,
        "calculated_at": now,
        "confidence": "heuristic" if loc else "unavailable",
    }
