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

import httpx
import socketio
import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.responses import JSONResponse

PORTFOLIO_ORIGIN = os.getenv("PORTFOLIO_ORIGIN", "https://fahed-jlassi.hatchable.site").rstrip("/")
PORTFOLIO_INGEST_URL = os.getenv(
    "PORTFOLIO_INGEST_URL",
    PORTFOLIO_ORIGIN + "/api/chat/ingest",
)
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
    probe_payload = {"action": "health_probe", "conversation_id": str(uuid.uuid4())}
    raw = json.dumps(probe_payload, separators=(",", ":"))
    timestamp = str(int(time.time()))
    headers = {
        "content-type": "application/json",
        "origin": PORTFOLIO_ORIGIN,
        "referer": PORTFOLIO_ORIGIN + "/",
        "user-agent": "Mozilla/5.0 (compatible; FahedPortfolioChat/1.0)",
        "x-chat-timestamp": timestamp,
        "x-chat-signature": sign_internal_body(raw, timestamp),
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(9.0, connect=4.0)) as client:
        home = await client.get(PORTFOLIO_ORIGIN + "/")
        route_get = await client.get(PORTFOLIO_INGEST_URL)
        probe_post = await client.post(PORTFOLIO_INGEST_URL, content=raw.encode("utf-8"), headers=headers)
    return {
        "ok": True,
        "service": "fahed-portfolio-chat",
        "socket_io": True,
        "redis": "ok",
        "ingest_url": PORTFOLIO_INGEST_URL,
        "secret_fingerprint": hashlib.sha256(SHARED_SECRET.encode("utf-8")).hexdigest()[:12],
        "probe": {
            "home": {"status": home.status_code, "body": home.text[:120]},
            "route_get": {"status": route_get.status_code, "body": route_get.text[:120]},
            "route_signed_post": {"status": probe_post.status_code, "body": probe_post.text[:180]},
        },
    }


def sign_internal_body(raw_body: str, timestamp: str) -> str:
    message = (timestamp + "." + raw_body).encode("utf-8")
    return hmac.new(SHARED_SECRET.encode("utf-8"), message, hashlib.sha256).hexdigest()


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


async def call_portfolio(payload: dict[str, Any]) -> dict[str, Any]:
    raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    timestamp = str(int(time.time()))
    signature = sign_internal_body(raw_body, timestamp)
    headers = {
        "content-type": "application/json",
        "origin": PORTFOLIO_ORIGIN,
        "referer": PORTFOLIO_ORIGIN + "/",
        "user-agent": "Mozilla/5.0 (compatible; FahedPortfolioChat/1.0)",
        "x-chat-timestamp": timestamp,
        "x-chat-signature": signature,
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(9.0, connect=4.0)) as client:
        response = await client.post(PORTFOLIO_INGEST_URL, content=raw_body.encode("utf-8"), headers=headers)
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise RuntimeError("Unexpected portfolio response")
        return result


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


@sio.on("visitor:message")
async def visitor_message(sid: str, data: Any) -> None:
    session = await sio.get_session(sid)
    if session.get("role") != "visitor" or not isinstance(data, dict):
        await sio.emit("chat:error", {"message": "This chat session is not available."}, to=sid)
        return

    ip = str(session.get("ip", "unknown"))
    if not await rate_allowed(ip):
        await sio.emit("chat:error", {"message": "Please wait a moment before sending another message."}, to=sid)
        return

    text = clean_text(data.get("text"), 1500)
    if not text:
        await sio.emit("chat:error", {"message": "Write a message before sending."}, to=sid)
        return

    current = await sio.get_session(sid)
    conversation_id = current.get("conversation_id")
    visitor_token = current.get("visitor_token")
    is_new = not conversation_id

    if is_new:
        visitor_name = clean_text(data.get("name"), 80)
        visitor_email = clean_text(data.get("email"), 254)
        if not visitor_name:
            await sio.emit("chat:error", {"message": "Please enter your name first."}, to=sid)
            return
        if visitor_email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", visitor_email):
            await sio.emit("chat:error", {"message": "Enter a valid email address or leave it blank."}, to=sid)
            return
        conversation_id = str(uuid.uuid4())
        visitor_token = secrets.token_urlsafe(32)
    else:
        if not isinstance(visitor_token, str) or len(visitor_token) < 24:
            await sio.emit("chat:error", {"message": "Your chat session needs to be restarted. Refresh this page and start a new chat."}, to=sid)
            return
        visitor_name = ""
        visitor_email = ""

    token_hash = hashlib.sha256(visitor_token.encode("utf-8")).hexdigest()
    try:
        result = await call_portfolio({
            "action": "visitor_message",
            "conversation_id": conversation_id,
            "visitor_token_hash": token_hash,
            "visitor_name": visitor_name,
            "visitor_email": visitor_email,
            "is_new": is_new,
            "text": text,
        })
    except httpx.HTTPStatusError as exc:
        print("portfolio_chat_ingest_http_error", exc.response.status_code, exc.response.text[:400], "is_new", is_new, "conversation_id", conversation_id, "ingest_url", PORTFOLIO_INGEST_URL, flush=True)
        await sio.emit("chat:error", {"message": "Message could not be delivered right now. Please try again."}, to=sid)
        return
    except (httpx.HTTPError, RuntimeError, ValueError, redis.RedisError) as exc:
        print("portfolio_chat_delivery_error", type(exc).__name__, str(exc)[:240], flush=True)
        await sio.emit("chat:error", {"message": "Message could not be delivered right now. Please try again."}, to=sid)
        return

    if is_new:
        await sio.save_session(sid, {
            "role": "visitor",
            "ip": ip,
            "conversation_id": conversation_id,
            "visitor_token": visitor_token,
        })
        await sio.enter_room(sid, room_for(conversation_id))
    await mark_visitor_online(conversation_id, sid)

    message = result.get("message", {})
    await sio.emit(
        "chat:ack",
        {
            "conversation_id": conversation_id,
            "visitor_token": visitor_token if is_new else None,
            "message": message,
        },
        to=sid,
    )
    await sio.emit(
        "chat:new_message",
        {
            "conversation_id": conversation_id,
            "visitor_name": visitor_name or result.get("visitor_name", "Visitor"),
            "visitor_email": visitor_email or result.get("visitor_email", ""),
            "message": message,
        },
        room="admins",
    )


@sio.on("visitor:resume")
async def visitor_resume(sid: str, data: Any) -> None:
    session = await sio.get_session(sid)
    if session.get("role") != "visitor" or not isinstance(data, dict):
        return
    conversation_id = data.get("conversation_id")
    visitor_token = data.get("visitor_token")
    try:
        conversation_id = str(uuid.UUID(str(conversation_id)))
    except (ValueError, TypeError, AttributeError):
        return
    if not isinstance(visitor_token, str) or len(visitor_token) < 24:
        return
    token_hash = hashlib.sha256(visitor_token.encode("utf-8")).hexdigest()
    try:
        result = await call_portfolio({
            "action": "visitor_history",
            "conversation_id": conversation_id,
            "visitor_token_hash": token_hash,
        })
    except httpx.HTTPStatusError as exc:
        print("portfolio_chat_history_http_error", exc.response.status_code, exc.response.text[:400], flush=True)
        await sio.emit("chat:error", {"message": "Could not restore this conversation. Please try again."}, to=sid)
        return
    except (httpx.HTTPError, RuntimeError, ValueError, redis.RedisError) as exc:
        print("portfolio_chat_history_error", type(exc).__name__, str(exc)[:240], flush=True)
        await sio.emit("chat:error", {"message": "Could not restore this conversation. Please try again."}, to=sid)
        return
    await sio.save_session(sid, {
        "role": "visitor",
        "ip": session.get("ip", "unknown"),
        "conversation_id": conversation_id,
        "visitor_token": visitor_token,
    })
    await sio.enter_room(sid, room_for(conversation_id))
    await mark_visitor_online(conversation_id, sid)
    await sio.emit("chat:history", result, to=sid)


@sio.on("admin:reply")
async def admin_reply(sid: str, data: Any) -> None:
    session = await sio.get_session(sid)
    if session.get("role") != "admin" or not isinstance(data, dict):
        return
    try:
        conversation_id = str(uuid.UUID(str(data.get("conversation_id"))))
    except (ValueError, TypeError, AttributeError):
        await sio.emit("chat:error", {"message": "Invalid conversation."}, to=sid)
        return
    text = clean_text(data.get("text"), 1500)
    if not text:
        await sio.emit("chat:error", {"message": "Write a reply first."}, to=sid)
        return
    try:
        result = await call_portfolio({
            "action": "admin_reply",
            "conversation_id": conversation_id,
            "text": text,
        })
    except httpx.HTTPStatusError as exc:
        print("portfolio_chat_reply_http_error", exc.response.status_code, exc.response.text[:400], flush=True)
        await sio.emit("chat:error", {"message": "Reply could not be delivered. Please try again."}, to=sid)
        return
    except (httpx.HTTPError, RuntimeError, ValueError, redis.RedisError) as exc:
        print("portfolio_chat_reply_error", type(exc).__name__, str(exc)[:240], flush=True)
        await sio.emit("chat:error", {"message": "Reply could not be delivered. Please try again."}, to=sid)
        return
    message = result.get("message", {})
    event = {"conversation_id": conversation_id, "message": message}
    await sio.emit("chat:message", event, room=room_for(conversation_id))
    await sio.emit("chat:message", event, room="admins")


# Render/uvicorn imports this ASGI application.
