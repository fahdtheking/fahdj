import hashlib
import hmac
import json
import time
import uuid

from fastapi.testclient import TestClient
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as service


def case_payload():
    return {
        "case_id": str(uuid.uuid4()),
        "tenant_id": "tradebridge-test-tenant",
        "objective": "Assess export opportunities for a Tunisian food product in the EU.",
        "language": "en",
        "origin_country": "Tunisia",
        "destination_country": "Germany",
        "product_name": "Olive oil",
        "hs_code": None,
        "product_specifications": "Extra virgin, bulk",
        "quantity": 20,
        "quantity_unit": "tonnes",
        "target_price": None,
        "currency": None,
        "incoterm": None,
        "certifications": [],
        "packaging": "Bulk",
        "delivery_location": None,
    }


def baseline_payload(case):
    return {
        "objective": case["objective"],
        "language": case["language"],
        "marketMetrics": {"status": "not_available", "marketSignalScore": None},
        "qualitySummary": {"evidenceGatePassed": False},
        "sources": [
            {
                "title": "EU official import guidance",
                "url": "https://food.ec.europa.eu/",
                "kind": "read-page",
                "sourceClass": "official-primary",
                "verificationStatus": "verified-page",
            }
        ],
    }


def invoke_signed(client, payload, secret="unit-test-secret"):
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode(),
        timestamp.encode() + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    return client.post(
        "/api/shadow-runs",
        content=raw,
        headers={
            "content-type": "application/json",
            "x-tradebridge-timestamp": timestamp,
            "x-tradebridge-signature": signature,
        },
    )


def test_graph_runs_all_nine_agents_in_order():
    case = case_payload()
    initial = {
        "case": case,
        "baseline": baseline_payload(case),
        "evidence": service.sources(baseline_payload(case)),
        "agent_stages": [],
        "artifacts": {},
        "tasks": [],
        "trace": [],
    }

    result = service.graph.invoke(initial)
    names = [item["agent_id"] for item in result["agent_stages"]]

    assert len(names) == 9
    assert len(set(names)) == 9
    assert names[-1] == "deal_room_coordinator"
    room = result["artifacts"]["deal_room_coordinator"]["review_room"]
    assert room["status"] == "pending_human_review"
    assert room["external_actions_executed"] is False
    assert all(task["status"] == "pending_human_review" for task in result["tasks"])


def test_signed_shadow_endpoint_returns_nine_stages(monkeypatch):
    monkeypatch.setattr(service, "SECRET", "unit-test-secret")
    client = TestClient(service.app)
    case = case_payload()
    payload = {
        "event": "tradebridge.shadow.run",
        "baselineRunId": "baseline-test-1234",
        "case": case,
        "baseline": baseline_payload(case),
    }

    response = invoke_signed(client, payload)
    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "shadow"
    assert body["authoritative"] is False
    assert body["agent_count"] == 9
    assert body["manual_review_required"] is True
    assert body["external_actions_executed"] is False


def test_unsigned_and_invalid_signature_are_rejected(monkeypatch):
    monkeypatch.setattr(service, "SECRET", "unit-test-secret")
    client = TestClient(service.app)
    response = client.post("/api/shadow-runs", json={})
    assert response.status_code == 401

    case = case_payload()
    payload = {
        "event": "tradebridge.shadow.run",
        "baselineRunId": "baseline-test-1234",
        "case": case,
        "baseline": baseline_payload(case),
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    response = client.post(
        "/api/shadow-runs",
        content=raw,
        headers={
            "content-type": "application/json",
            "x-tradebridge-timestamp": str(int(time.time())),
            "x-tradebridge-signature": "0" * 64,
        },
    )
    assert response.status_code == 401


def test_root_and_health_are_available():
    client = TestClient(service.app)
    assert client.get("/").status_code == 200
    assert client.get("/health").json()["agent_count"] == 9
