import json
import os

import pytest
from fastapi.testclient import TestClient

SECRET = "test-secret"


@pytest.fixture()
def client(conn, dsn):
    os.environ["WORKFLOW_DSN"] = dsn
    os.environ["WHATSAPP_APP_SECRET"] = SECRET
    from engine.api import app
    return TestClient(app)


def body(msg_id="wamid.api1", sender="91999", text="I want a refund please"):
    return {"entry": [{"changes": [{"value": {"messages": [
        {"id": msg_id, "from": sender, "type": "text", "text": {"body": text},
         "timestamp": "1"}]}}]}]}


def post(client, payload, signature=None, secret=SECRET):
    raw = json.dumps(payload).encode()
    from engine.service import sign
    headers = {"x-hub-signature-256": signature or sign(secret, raw),
               "content-type": "application/json"}
    return client.post("/webhooks/whatsapp", content=raw, headers=headers)


def test_a_signed_webhook_is_accepted_and_persisted(client, conn):
    r = post(client, body())
    assert r.status_code == 200
    assert r.json()["accepted"] == 1
    assert conn.execute("select count(*) as n from workflow_runs").fetchone()["n"] == 1


def test_an_unsigned_webhook_is_rejected(client, conn):
    r = post(client, body(), signature="sha256=nope")
    assert r.status_code == 401
    assert conn.execute("select count(*) as n from webhook_receipts").fetchone()["n"] == 0


def test_a_redelivered_webhook_reports_a_duplicate(client, conn):
    post(client, body())
    r = post(client, body())
    assert r.json() == {"accepted": 0, "duplicates": 1, "run_ids": []}
    assert conn.execute("select count(*) as n from workflow_runs").fetchone()["n"] == 1


def test_drain_runs_every_step_and_the_run_is_readable(client, conn):
    run_id = post(client, body()).json()["run_ids"][0]
    out = client.post("/drain").json()
    assert out["steps"] == 3
    run = client.get(f"/runs/{run_id}").json()
    assert run["run"]["status"] == "SUCCEEDED"
    assert [s["step_name"] for s in run["steps"]] == ["classify", "crm_contact", "crm_deal"]
    assert conn.execute("select count(*) as n from crm_deals").fetchone()["n"] == 1
    events = client.get(f"/audit/{run_id}").json()["events"]
    assert events[0]["event_type"] == "RUN_CREATED" and len(events) == 4


def test_a_sender_over_their_burst_is_throttled_then_recovers(client, conn):
    from engine import api
    accepted = 0
    for i in range(int(api.SENDER_CAPACITY) + 1):
        r = post(client, body(msg_id=f"wamid.burst{i}", sender="91888"))
        if r.status_code == 429:
            assert r.headers["retry-after"]
            break
        accepted += 1
    assert accepted == int(api.SENDER_CAPACITY)
    # two minutes of refill later the same sender is allowed again
    conn.execute("update rate_limit_buckets set updated_at = now() - interval '2 minutes' "
                 "where key = %s", ("wa:91888",))
    assert post(client, body(msg_id="wamid.after", sender="91888")).status_code == 200


def test_a_throttled_request_persists_nothing(client, conn):
    from engine import api
    for i in range(int(api.SENDER_CAPACITY) + 1):
        r = post(client, body(msg_id=f"wamid.x{i}", sender="91777"))
        if r.status_code == 429:
            break
    count = conn.execute("select count(*) as n from webhook_receipts").fetchone()["n"]
    assert count == int(api.SENDER_CAPACITY)


def test_reconcile_endpoint_resolves_a_timed_out_step(client, conn, dsn):
    from engine import service
    from engine.adapters import AmbiguousError, Crm, KeywordClassifier

    run_id = post(client, body(msg_id="wamid.rec")).json()["run_ids"][0]

    class Ambiguous(Crm):
        def create_deal(self, *args, **kwargs):
            super().create_deal(*args, **kwargs)
            raise AmbiguousError("timeout")

    c = service.connect(dsn) if hasattr(service, "connect") else None
    from engine.db import connect
    c = connect(dsn)
    for _ in range(2):
        step = service.claim_step(c)
        service.run_step(c, step, KeywordClassifier(), Crm(c))
    step = service.claim_step(c)
    service.run_step(c, step, KeywordClassifier(), Ambiguous(c))
    c.close()

    r = client.post(f"/reconcile/{step['id']}", json={"landed": True})
    assert r.status_code == 200 and r.json()["landed"] is True
    assert client.get(f"/runs/{run_id}").json()["run"]["status"] == "SUCCEEDED"
    assert conn.execute("select count(*) as n from crm_deals").fetchone()["n"] == 1


def test_a_service_token_authenticates_an_internal_caller(client, conn, monkeypatch):
    monkeypatch.setenv("AUTOMATION_TOKEN", "test-token")
    raw = json.dumps(body(msg_id="wamid.token", sender="91666")).encode()
    r = client.post("/webhooks/whatsapp", content=raw,
                    headers={"x-automation-token": "test-token",
                             "content-type": "application/json"})
    assert r.status_code == 200 and r.json()["accepted"] == 1
    bad = client.post("/webhooks/whatsapp", content=raw,
                      headers={"x-automation-token": "wrong", "content-type": "application/json"})
    assert bad.status_code == 401


def test_health_reports_the_database(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_root_serves_a_landing_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "WhatsApp to CRM workflow engine" in r.text
    assert "placeholder value, not a secret" in r.text
