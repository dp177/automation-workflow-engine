"""HTTP surface: the webhook WhatsApp would call, plus a small read API.

The handler returns 200 only after the event is persisted and its steps enqueued
(D5). It returns 429 when the sender is over their allowance, without persisting,
so the provider's own retry delivers it later.
"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel

from . import service
from .adapters import Crm, KeywordClassifier
from .db import apply_schema, connect
from .ratelimit import take


@asynccontextmanager
async def lifespan(_: FastAPI):
    # The service owns its schema (see db.SCHEMA); create it on boot so a fresh
    # database needs no manual step. Every statement is "if not exists".
    with connect() as conn:
        apply_schema(conn)
    yield


app = FastAPI(title="WhatsApp to CRM workflow engine", lifespan=lifespan)

SENDER_CAPACITY = 30.0        # messages a single sender may burst
SENDER_REFILL_PER_SECOND = 0.5  # then one every two seconds
PROVIDER_CAPACITY = 600.0
PROVIDER_REFILL_PER_SECOND = 10.0


def secret() -> str:
    return os.environ.get("WHATSAPP_APP_SECRET", "test-secret")


class ReconcileRequest(BaseModel):
    landed: bool
    output: dict | None = None


@app.get("/health")
def health():
    """Readiness: the process is up and the database answers."""
    with connect() as conn:
        conn.execute("select 1").fetchone()
    return {"status": "ok"}


@app.post("/webhooks/whatsapp")
async def whatsapp_webhook(request: Request):
    raw = await request.body()
    try:
        payload = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(400, "invalid json")

    events = service.normalize_whatsapp(payload)
    with connect() as conn:
        # Allowance is spent before anything is persisted: a throttled request must
        # leave no trace, so the provider's retry is the only copy of the message.
        allowed, _ = take(conn, "provider:whatsapp", PROVIDER_CAPACITY,
                          PROVIDER_REFILL_PER_SECOND)
        if not allowed:
            return Response(status_code=429, headers={"Retry-After": "1"})
        for sender in {e["from"] for e in events}:
            allowed, _ = take(conn, f"wa:{sender}", SENDER_CAPACITY,
                              SENDER_REFILL_PER_SECOND)
            if not allowed:
                return Response(status_code=429, headers={"Retry-After": "2"})
        try:
            result = service.ingest(
                conn, "whatsapp", payload, raw,
                request.headers.get("x-hub-signature-256"), secret(),
                token=request.headers.get("x-automation-token"),
                service_token=os.environ.get("AUTOMATION_TOKEN"))
        except (service.InvalidSignature, service.InvalidToken):
            raise HTTPException(401, "bad signature")
    return {"accepted": result.accepted, "duplicates": result.duplicates,
            "run_ids": result.run_ids}


@app.post("/drain")
def drain(limit: int = 20):
    """Run the worker inline so the demo needs no background process."""
    results = []
    with connect() as conn:
        crm = Crm(conn)
        for _ in range(limit):
            step = service.claim_step(conn)
            if step is None:
                break
            results.append(service.run_step(conn, step, KeywordClassifier(), crm))
    return {"steps": len(results), "results": results}


@app.get("/runs/{run_id}")
def get_run(run_id: str):
    with connect() as conn:
        run = conn.execute("select * from workflow_runs where id = %s", (run_id,)).fetchone()
        if run is None:
            raise HTTPException(404, "run not found")
        steps = conn.execute(
            "select step_name, ordinal, status, attempts, last_error, output "
            "from workflow_steps where run_id = %s order by ordinal", (run_id,)).fetchall()
    return {"run": {"id": str(run["id"]), "status": run["status"],
                    "context": run["context"]}, "steps": steps}


@app.post("/reconcile/{step_id}")
def reconcile(step_id: str, req: ReconcileRequest):
    with connect() as conn:
        try:
            return service.resolve_reconciliation(conn, step_id, req.landed, req.output)
        except ValueError as exc:
            raise HTTPException(409, str(exc))


@app.get("/audit/{run_id}")
def audit(run_id: str):
    with connect() as conn:
        rows = conn.execute(
            "select seq, event_type, actor_type, actor_id, payload, created_at "
            "from audit_events where aggregate_type = 'run' and aggregate_id = %s "
            "order by seq", (run_id,)).fetchall()
    return {"events": [dict(r) | {"created_at": r["created_at"].isoformat()} for r in rows]}
