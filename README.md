# TradeBridge Agents — shadow service

Standalone Python 3.12 service for the TradeBridge nine-stage LangGraph workflow. It runs alongside the Hatchable research agent in non-authoritative shadow mode.

## Safety boundary

- Hatchable remains the source of truth and persists each shadow result.
- All nine stages share one validated case and return structured artifacts.
- Service requests require timestamped HMAC-SHA256 signatures.
- The deal-room node only creates a human-review queue.
- No messages, company contacts, marketplace publication, purchasing, funding decisions or signatures are executed.
- This first release is stateless. No expiring free database is used.

## Deploy

Render uses the Dockerfile in this repository. Set these environment variables in the Render service:

- `TRADEBRIDGE_SHARED_SECRET`: same secret as the Hatchable `TRADEBRIDGE_OPERATOR_KEY`.
- `TAVILY_API_KEY`: optional; enables public search.
- `LLM_ENABLED=false`: keep model calls disabled during the initial shadow comparison.

Health: `GET /health`

Shadow API: `POST /api/shadow-runs` — timestamped HMAC headers required.

## Source bundle

The pinned source bundle is split into `tradebridge-agents-src-01.b64` … `-05.b64` for GitHub Contents API upload. Locally, reconstruct and extract it with:

```bash
cat tradebridge-agents-src-*.b64 | base64 -d > tradebridge-agents-src.zip
unzip tradebridge-agents-src.zip
```

The Docker build reconstructs the same archive automatically.

## Local development

Extract the source bundle, then follow `tradebridge-agents/README.md` and `docker-compose.yml`.

This is an engineering preview, not a production multi-tenant service. Before production: tenant authentication/isolation, replay protection, durable task/event storage, observability, automated evals, bounded provider retries and security review.
