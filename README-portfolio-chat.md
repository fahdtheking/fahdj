# Portfolio Socket.IO chat service

A separate Python Socket.IO service used by the public portfolio chat widget and the private owner inbox.

## Architecture

- Visitors connect through Socket.IO and can only resume their own conversation using a random browser-held token.
- The Socket.IO service persists messages through a signed server-to-server request to the portfolio's Hatchable API.
- Conversation and message records live in the portfolio's managed PostgreSQL database.
- The dashboard reads and manages conversations through Hatchable API routes declared `access = 'admin'`.
- Admin Socket.IO connections use a short-lived ticket minted by the protected Hatchable admin endpoint.
- This service does not store messages on its local filesystem.

## Render configuration

Runtime: Python
Build command: `pip install -r requirements-chat.txt`
Start command: `uvicorn chat_server:application --host 0.0.0.0 --port $PORT`
Region: Frankfurt
Plan: Free

Required environment variables:

- `PORTFOLIO_ORIGIN` — public portfolio origin.
- `PORTFOLIO_INGEST_URL` — portfolio's signed ingest endpoint.
- `PORTFOLIO_CHAT_SHARED_SECRET` — random shared secret. Configure it in Render only; never commit it.
- `REDIS_URL` — Render Key Value internal URL for the Frankfurt Redis-compatible instance.

## Local run

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-chat.txt
export PORTFOLIO_CHAT_SHARED_SECRET='use-a-long-random-local-secret'
export PORTFOLIO_ORIGIN='http://localhost:8000'
export PORTFOLIO_INGEST_URL='http://localhost:8000/api/chat/ingest'
uvicorn chat_server:application --reload
```

## Redis responsibilities

Redis (Render Key Value / Valkey) is used for Socket.IO's cross-instance pub/sub adapter, visitor presence, per-IP rate limits and one-time admin-ticket replay prevention. Its free instance is ephemeral; Postgres remains the source of truth for every conversation and message.

## Operational note

The Render free service may sleep when idle. The first visitor connection after a sleep can take longer while the instance wakes. Messages remain in the portfolio database across service restarts.
