from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from typing import Any

import socketio
import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.responses import JSONResponse

PORTFOLIO_ORIGIN = os.getenv("PORTFOLIO_ORIGIN", "https://fahed-jlassi.hatchable.site").rstrip("/")
SHARED_SECRET = os.getenv("PORTFOLIO_CHAT_SHARED_SECRET", "")
REDIS_URL = os.getenv("REDIS_URL", "")

if len(SHARED_SECRET) < 48:
    raise RuntimeError("PORTFOLIO_CHAT_SHARED_SECRET must be a long random secret")
if not REDIS_URL.startswith(("redis://", "rediss://")):
    raise RuntimeError("REDIS_URL must be a Render Key Value connection URL")

redis_client = redis.from_url(
    REDIS_URL,
    decode_responses=True,
    socket_connect_timeout=4,
    socket_timeout=4,
    health_check_interval=30,
    max_connections=40,
)

sio = socketio.AsyncServer(
    client_manager=socketio.AsyncRedisManager(REDIS_URL, channel="fahed_portfolio_chat"),
    async_mode="asgi",
    cors_allowed_origins=[PORTFOLIO_ORIGIN],
    logger=False,
    engineio_logger=False,
    ping_interval=25,
    ping_timeout=35,
    max_http_buffer_size=16_384,
)
health_app = FastAPI(title="Portfolio Socket.IO Chat", docs_url=None, redoc_url=None)
application = socketio.ASGIApp(sio, other_asgi_app=health_app)

# Redis holds only ephemeral coordination state. Postgres remains the durable message store.
ONLINE_TTL_SECONDS = 180


@health_app.get("/")
async def root() -> dict[str, Any]:
    return {"service": "fahed-portfolio-chat", "ok": True, "transport": "socket.io"}


@health_app.get("/health")
async def health() -> dict[str, Any]:
    await redis_client.ping()
    return {"ok": True, "service": "fahed-portfolio-chat", "socket_io": True, "redis": "ok"}


async def verify_admin_ticket(ticket: str) -> dict[str, Any] | None:
    try:
        encoded, supplied = ticket.split(".", 1)
        expected = hmac.new(
            SHARED_SECRET.encode("utf-8"),
            encoded.encode("ascii"),
            hashlib.sha256,
        ).digest()
        supplied_bytes = base64.urlsafe_b64decode(supplied + "=" * (-len(supplied) % 4))
        if not hmac.compare_digest(expected, supplied_bytes):
            return None
        payload_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        payload = json.loads(payload_bytes.decode("utf-8"))
        now = time.time()
        if payload.get("role") != "admin" or float(payload.get("exp", 0)) < now:
            return None
        nonce = str(payload.get("nonce", ""))
        if not nonce:
            return None
        claimed = await redis_client.set(f"chat:admin-ticket:{nonce}", "1", ex=90, nx=True)
        return payload if claimed else None
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        return None


async def verify_chat_ticket(ticket: Any, expected_event: str, expected_role: str) -> dict[str, Any] | None:
    if not isinstance(ticket, dict):
        return None
    payload = ticket.get("payload")
    signature = ticket.get("signature")
    if not isinstance(payload, dict) or not isinstance(signature, str):
        return None
    try:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        expected = hmac.new(SHARED_SECRET.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return None
        now = time.time()
        if payload.get("event") != expected_event or payload.get("role") != expected_role:
            return None
        expiry = float(payload.get("exp", 0))
        if expiry < now:
            return None
        nonce = str(payload.get("nonce", ""))
        if not nonce:
            return None
        ttl = max(1, min(120, int(expiry - now)))
        claimed = await redis_client.set(f"chat:signed-ticket:{nonce}", "1", ex=ttl, nx=True)
        return payload if claimed else None
    except (ValueError, TypeError, KeyError, json.JSONDecodeError, redis.RedisError):
        return None



def clean_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    # Preserve ordinary line breaks but remove control characters.
    value = "".join(ch for ch in value if ch in "\n\t" or ord(ch) >= 32)
    return value.strip()[:limit]


async def rate_allowed(ip: str) -> bool:
    # Hash the IP so Redis keys don't contain raw network identifiers.
    ip_key = hashlib.sha256(ip.encode("utf-8")).hexdigest()
    key = f"chat:rate:{ip_key}"
    count = await redis_client.incr(key)
    if count == 1:
        await redis_client.expire(key, 60)
    return count <= 8


async def mark_visitor_online(conversation_id: str, sid: str) -> None:
    key = f"chat:presence:{conversation_id}"
    await redis_client.sadd(key, sid)
    await redis_client.expire(key, ONLINE_TTL_SECONDS)
    await sio.emit("chat:presence", {"conversation_id": conversation_id, "online": True}, room="admins")


async def mark_visitor_offline(conversation_id: str, sid: str) -> None:
    key = f"chat:presence:{conversation_id}"
    await redis_client.srem(key, sid)
    remaining = await redis_client.scard(key)
    if remaining == 0:
        await redis_client.delete(key)
        await sio.emit("chat:presence", {"conversation_id": conversation_id, "online": False}, room="admins")


def room_for(conversation_id: str) -> str:
    return "conversation:" + conversation_id


@sio.event
async def connect(sid: str, environ: dict[str, Any], auth: Any = None) -> bool | None:
    origin = environ.get("HTTP_ORIGIN", "").rstrip("/")
    if origin != PORTFOLIO_ORIGIN:
        return False

    auth = auth if isinstance(auth, dict) else {}
    role = auth.get("role", "visitor")
    if role == "admin":
        ticket = auth.get("ticket")
        claims = await verify_admin_ticket(ticket) if isinstance(ticket, str) else None
        if not claims:
            return False
        await sio.save_session(sid, {"role": "admin"})
        await sio.enter_room(sid, "admins")
        return None

    remote = environ.get("REMOTE_ADDR") or "unknown"
    await sio.save_session(sid, {"role": "visitor", "ip": remote})
    return None


@sio.event
async def disconnect(sid: str) -> None:
    try:
        session = await sio.get_session(sid)
        conversation_id = session.get("conversation_id")
        if conversation_id and session.get("role") == "visitor":
            await mark_visitor_offline(conversation_id, sid)
    except (KeyError, redis.RedisError):
        return


@sio.on("visitor:join")
async def visitor_join(sid: str, data: Any) -> None:
    session = await sio.get_session(sid)
    if session.get("role") != "visitor" or not isinstance(data, dict):
        return
    claims = await verify_chat_ticket(data.get("ticket"), "visitor_join", "visitor")
    if not claims:
        await sio.emit("chat:error", {"message": "Your chat session could not be restored. Refresh and try again."}, to=sid)
        return
    conversation_id = claims.get("conversation_id")
    try:
        conversation_id = str(uuid.UUID(str(conversation_id)))
    except (ValueError, TypeError, AttributeError):
        return
    await sio.save_session(sid, {
        "role": "visitor",
        "ip": session.get("ip", "unknown"),
        "conversation_id": conversation_id,
    })
    await sio.enter_room(sid, room_for(conversation_id))
    await mark_visitor_online(conversation_id, sid)


@sio.on("visitor:publish")
async def visitor_publish(sid: str, data: Any) -> None:
    session = await sio.get_session(sid)
    if session.get("role") != "visitor" or not isinstance(data, dict):
        return
    claims = await verify_chat_ticket(data.get("ticket"), "visitor_message", "visitor")
    if not claims:
        await sio.emit("chat:error", {"message": "Message could not be broadcast. Please reconnect and retry."}, to=sid)
        return
    conversation_id = claims.get("conversation_id")
    try:
        conversation_id = str(uuid.UUID(str(conversation_id)))
    except (ValueError, TypeError, AttributeError):
        return
    if session.get("conversation_id") != conversation_id:
        await sio.save_session(sid, {
            "role": "visitor",
            "ip": session.get("ip", "unknown"),
            "conversation_id": conversation_id,
        })
        await sio.enter_room(sid, room_for(conversation_id))
        await mark_visitor_online(conversation_id, sid)
    message = claims.get("message")
    if not isinstance(message, dict) or message.get("sender") != "visitor":
        return
    event = {
        "conversation_id": claims["conversation_id"],
        "visitor_name": str(claims.get("visitor_name") or "Visitor")[:80],
        "visitor_email": str(claims.get("visitor_email") or "")[:254],
        "message": message,
    }
    await sio.emit("chat:new_message", event, room="admins")


@sio.on("admin:publish")
async def admin_publish(sid: str, data: Any) -> None:
    session = await sio.get_session(sid)
    if session.get("role") != "admin" or not isinstance(data, dict):
        return
    claims = await verify_chat_ticket(data.get("ticket"), "admin_message", "admin")
    if not claims:
        await sio.emit("chat:error", {"message": "Reply could not be broadcast. Refresh the inbox and retry."}, to=sid)
        return
    try:
        conversation_id = str(uuid.UUID(str(claims.get("conversation_id"))))
    except (ValueError, TypeError, AttributeError):
        return
    message = claims.get("message")
    if not isinstance(message, dict) or message.get("sender") != "admin":
        return
    event = {"conversation_id": conversation_id, "message": message}
    await sio.emit("chat:message", event, room=room_for(conversation_id))
    await sio.emit("chat:message", event, room="admins")


# Render/uvicorn imports this ASGI application.
