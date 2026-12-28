"""Keeps the n8n workflow and the engine from drifting apart.

The n8n workflow cannot be executed in this sandbox (a local n8n install needs more
than one shell call allows), so this test pins the contract the workflow depends on:
URLs, header name, the HMAC the Code node computes, and the field its IF node
branches on. If the engine changes any of those, this fails before the workflow
breaks silently.
"""
import json
import os
import pathlib

import pytest

WORKFLOW = pathlib.Path(__file__).resolve().parents[1] / "workflows" / "whatsapp_to_crm.json"


@pytest.fixture(scope="module")
def workflow():
    return json.loads(WORKFLOW.read_text())


def node(workflow, name):
    return next(n for n in workflow["nodes"] if n["name"] == name)


def test_the_webhook_node_path_matches_the_entry_point(workflow):
    webhook = node(workflow, "WhatsApp webhook")
    assert webhook["parameters"]["httpMethod"] == "POST"
    assert webhook["parameters"]["path"] == "whatsapp"
    assert webhook["parameters"]["responseMode"] == "onReceived"


def test_the_ingest_node_targets_the_engines_webhook_with_a_service_token(workflow):
    ingest = node(workflow, "Engine ingest")
    assert ingest["parameters"]["url"].endswith("/webhooks/whatsapp")
    headers = {h["name"]: h["value"] for h in
               ingest["parameters"]["headerParameters"]["parameters"]}
    assert "x-automation-token" in headers
    assert ingest["parameters"]["options"]["retry"]["retry"]["maxTries"] >= 2


def test_the_workflow_has_no_code_node(workflow):
    # n8n's task-runner sandbox disallows require() and does not expose crypto, so a
    # Code node cannot compute the HMAC; the internal hop uses a service token instead.
    assert all(n["type"] != "n8n-nodes-base.code" for n in workflow["nodes"])


def test_the_drain_node_targets_the_step_runner(workflow):
    assert node(workflow, "Run steps")["parameters"]["url"].endswith("/drain")


def test_the_if_node_branches_on_the_accepted_field(workflow):
    condition = node(workflow, "Accepted?")["parameters"]["conditions"]["conditions"][0]
    assert condition["leftValue"] == "={{ $json.accepted }}"


def test_the_provider_signature_path_still_works(conn, dsn):
    """The HMAC path is still the provider path; the token is only for the internal hop."""
    from fastapi.testclient import TestClient

    from engine.service import sign

    os.environ["WORKFLOW_DSN"] = dsn
    os.environ["WHATSAPP_APP_SECRET"] = "test-secret"
    from engine.api import app

    client = TestClient(app)
    raw = json.dumps({"entry": [{"changes": [{"value": {"messages": [
        {"id": "wamid.contract", "from": "91999", "type": "text",
         "text": {"body": "refund please"}, "timestamp": "1"}]}}]}]}).encode()

    # exactly the Code node's computation: 'sha256=' + hmac_sha256(secret, raw)
    ok = client.post("/webhooks/whatsapp", content=raw,
                     headers={"x-hub-signature-256": sign("test-secret", raw),
                              "content-type": "application/json"})
    assert ok.status_code == 200 and ok.json()["accepted"] == 1

    bad = client.post("/webhooks/whatsapp", content=raw,
                      headers={"x-hub-signature-256": "sha256=00",
                               "content-type": "application/json"})
    assert bad.status_code == 401
