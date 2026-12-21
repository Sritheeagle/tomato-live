import random
import time
from typing import Annotated, Literal
from uuid import uuid4

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends
from fastapi.security import HTTPBearer
from pydantic import BaseModel, Field

from .core import cfg, db, one, require, run
from .location import Ping, Point, ping

router = APIRouter(prefix="/api")
hasher = PasswordHasher()


def token(i, kind="access", j=None):
    return jwt.encode(
        dict(
            sub=i,
            jti=j or str(uuid4()),
            kind=kind,
            iss="tomato",
            iat=int(time.time()),
            exp=int(time.time())
            + (cfg.access_token_expire_minutes * 60 if kind == "access" else 604800),
        ),
        cfg.jwt_secret_key,
        algorithm="HS256",
    )


def decode(s, kind):
    try:
        d = jwt.decode(
            s,
            cfg.jwt_secret_key,
            algorithms=["HS256"],
            issuer="tomato",
            options={"require": ["sub", "exp", "iat", "jti", "kind"]},
        )
    except jwt.InvalidTokenError:
        require(False, "INVALID_TOKEN", 401)
    require(d["kind"] == kind, "INVALID_TOKEN", 401)
    return d


def current(b=Depends(HTTPBearer(auto_error=False))):
    require(b, "AUTH_REQUIRED", 401)
    i = decode(b.credentials, "access")["sub"]
    with db.connect() as c:
        u = one(c, "select id,role from users where enabled and id=:i", i=i)
    require(u, "INVALID_TOKEN", 401)
    return u


User = Annotated[dict, Depends(current)]


def allow(u, role, i=None):
    require(u["role"] == role and (i is None or i == u["id"]), "FORBIDDEN", 403)


def access(u, o):
    require(
        u["role"] == "ADMIN"
        or u["id"] in (o["customer_id"], o["restaurant_id"], o["assigned_rider_id"]),
        "FORBIDDEN",
        403,
    )


def pair(c, i):
    j = str(uuid4())
    run(c, "insert into refresh_tokens values(:j,:i,now()+interval '7 days')", j=j, i=i)
    return dict(
        id=i,
        access_token=token(i),
        refresh_token=token(i, "refresh", j),
        token_type="bearer",
    )


class Credentials(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", max_length=254)
    password: str = Field(min_length=10, max_length=128)


class Register(Credentials):
    role: Literal["CUSTOMER", "RESTAURANT", "RIDER"] = "CUSTOMER"
    location: Point | None = None
    name: str = Field("Restaurant", max_length=100)


def create(c, role, email=None, password=None, p=None, capacity=1, name="Restaurant"):
    i = run(
        c,
        "insert into users(role,email,password) values(:r,:e,:p) on conflict do nothing returning id",
        r=role,
        e=email,
        p=password,
    ).scalar()
    require(i, "EMAIL_TAKEN")
    if role == "RIDER":
        run(c, "insert into riders(id,capacity) values(:i,:n)", i=i, n=capacity)
    if role == "CUSTOMER":
        run(c, "insert into customers values(:i)", i=i)
    if role == "RESTAURANT":
        require(p, "LOCATION_REQUIRED", 422)
        run(
            c,
            "insert into restaurants values(:i,:n,:a,:b)",
            i=i,
            n=name,
            a=p.lat,
            b=p.lng,
        )
    return i


@router.post("/auth/register")
def register(b: Register):
    h = hasher.hash(b.password)
    with db.begin() as c:
        return pair(c, create(c, b.role, b.email.lower(), h, b.location, name=b.name))


@router.post("/auth/login")
def login(b: Credentials):
    with db.begin() as c:
        a = one(c, "select * from users where email=:e and enabled", e=b.email.lower())
        require(a and a["password"], "INVALID_LOGIN", 401)
        try:
            hasher.verify(a["password"], b.password)
        except VerifyMismatchError:
            require(False, "INVALID_LOGIN", 401)
        return pair(c, a["id"])


class Refresh(BaseModel):
    refresh_token: str


def revoke(c, b):
    d = decode(b.refresh_token, "refresh")
    require(
        run(
            c,
            "delete from refresh_tokens where id=:j and expires_at>now() returning user_id",
            j=d["jti"],
        ).scalar()
        == d["sub"],
        "REVOKED",
        401,
    )
    return d["sub"]


@router.post("/auth/refresh")
def rotate(b: Refresh):
    with db.begin() as c:
        return pair(c, revoke(c, b))


@router.post("/auth/logout")
def logout(b: Refresh):
    with db.begin() as c:
        revoke(c, b)
    return {"revoked": True}


@router.get("/auth/me")
def me(u: User):
    return u


class Actors(BaseModel):
    riders: int = Field(ge=0, le=1000)
    restaurants: int = Field(ge=0, le=1000)
    customers: int = Field(ge=0, le=2000)
    near: Point
    rider_capacity: int = Field(ge=1, le=100)


def actors(b: Actors):
    out: dict[str, list] = {}
    with db.begin() as c:
        for key in ["riders", "restaurants", "customers"]:
            out[key] = []
            for n in range(getattr(b, key)):
                p = Ping(
                    lat=max(-85, min(85, b.near.lat + random.uniform(-0.003, 0.003))),
                    lng=max(-180, min(180, b.near.lng + random.uniform(-0.003, 0.003))),
                )
                i = create(
                    c,
                    key[:-1].upper(),
                    p=p,
                    capacity=b.rider_capacity,
                    name=f"Restaurant {n + 1}",
                )
                a = dict(id=i, token=token(i))
                if key == "riders":
                    ping(i, p)
                    a["capacity"] = b.rider_capacity
                out[key].append(a)
    return out


if cfg.enable_eval_hooks:
    router.post("/eval/actors")(actors)
