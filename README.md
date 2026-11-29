# TradeBridge Agents — shadow workflow

Standalone Python 3.12 / FastAPI service with a deterministic nine-stage LangGraph workflow. It runs beside the existing Hatchable research agent as a **non-authoritative shadow execution**.

## Architecture

1. Market Intelligence
2. Export Readiness
3. Buyer & Supplier Scout
4. Trade Matchmaker
5. Market-Entry & Missions
6. Compliance Navigator
7. Logistics Planner
8. Export Support Guide
9. Deal-Room Coordinator

The initial nodes are deliberately deterministic. They consume a validated business case and a compact, server-verified snapshot of the primary TradeBridge run. They do not make separate model calls or invent unsupported market facts.

## Safety boundary

- Hatchable remains the source of truth and stores each shadow result.
- Every request requires timestamped HMAC-SHA256 authentication.
- Shadow outputs are review tasks and structured artifacts, not commercial decisions.
- No email, WhatsApp, company contact, publication, booking, order, payment, legal clearance or freight quote is executed.
- The deal room only creates a human-review queue.
- This first release is stateless; it has no disposable free database.

## Render deployment

The Dockerfile is built by Render from the `main` branch.

Set the Render environment variable:

- `TRADEBRIDGE_SHARED_SECRET`: paste the exact value of the existing Hatchable `TRADEBRIDGE_OPERATOR_KEY`. Do this through Render's Environment page; do not commit it or send it in chat.

Keep the secret value private. The Hatchable proxy verifies the browser's signed request, loads the trusted baseline from its own database, then signs the compact server-to-server payload for this service.

Public health routes:

- `GET /`
- `GET /health`

Signed endpoint:

- `POST /api/shadow-runs`

## Local development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
uvicorn app:app --reload
```

## Current maturity

This is an engineering preview, not production multi-tenant infrastructure. Before customer data or production use, add tenant authentication and database isolation, replay protection/idempotency, durable task/event storage, structured observability, explicit per-agent evaluation datasets, retry/circuit-breaker policy and an independent security review.
