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
from fastapi.responses import HTMLResponse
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


HOME = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>WhatsApp to CRM workflow engine</title>
<style>
  body { font: 16px/1.55 -apple-system, Segoe UI, Roboto, sans-serif; margin: 0; background: #fbfbfa; color: #1d1d1b; }
  main { max-width: 46rem; margin: 0 auto; padding: 3rem 1.25rem 4rem; }
  h1 { font-size: 1.9rem; margin: 0 0 .35rem; letter-spacing: -0.01em; }
  .sub { color: #6b6b66; margin: 0 0 2rem; font-size: .95rem; }
  h2 { font-size: .8rem; text-transform: uppercase; letter-spacing: .08em; color: #6b6b66; margin: 2.4rem 0 .7rem; }
  p { margin: 0 0 1rem; }
  .num { border-left: 3px solid #1d1d1b; padding: .2rem 0 .2rem 1rem; }
  code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .86rem; }
  pre { background: #f1f0ec; padding: .85rem 1rem; border-radius: 4px; white-space: pre-wrap; word-break: break-word; }
  ul { padding-left: 1.1rem; }
  li { margin-bottom: .5rem; }
  a { color: #1d1d1b; }
  footer { margin-top: 3rem; padding-top: 1rem; border-top: 1px solid #e2e1dc; color: #6b6b66; font-size: .85rem; }
</style>
</head>
<body>
<main>
<h1>WhatsApp to CRM workflow engine</h1>
<p class="sub">A provider webhook becomes a durable run of three steps, with deduplication, retries and an audit trail.</p>
<p>A WhatsApp provider webhook is verified, deduplicated and turned into a durable run with three steps: classify the message, create or update the CRM contact, then open a deal. Each step retries with a backoff, and every attempt is written to an audit trail you can read back. A redelivery of the same provider event is absorbed by its dedup key instead of starting a second run.</p>
<h2>What the numbers say</h2>
<p class="num">One signed webhook produced one run with <strong>three succeeded steps</strong>, one contact and one deal. The same event redelivered returned <code>{"accepted":0,"duplicates":1}</code>. Both are recorded in <code>docs/live-deploy.txt</code>.</p>
<h2>What you can try here</h2>
<p>This deployed instance is a demo. Its automation token is a placeholder value, not a secret; a real deployment would keep it in an environment secret and rotate it.</p>
<ul>
  <li><code>GET /health</code> reports readiness, including a query against the database.</li>
  <li><code>POST /webhooks/whatsapp</code> is not open to strangers: it requires an HMAC signature over the exact body, and an unsigned call is refused with <code>401 bad signature</code>.</li>
  <li>The signed path is proven by the test suite and by the recorded n8n run in <code>docs/n8n-run-output.txt</code>, rather than by inviting anyone to forge an event.</li>
  <li><code>GET /runs/{run_id}</code> and <code>GET /audit/{run_id}</code> read a run and its audit trail, given an id from a run you created.</li>
</ul>
<h2>Source</h2>
<p><a href="https://github.com/dp177/automation-workflow-engine">github.com/dp177/automation-workflow-engine</a></p>
<footer>This instance runs on Render's free tier, so it sleeps when idle and the first request can take about 50 seconds. The free Postgres behind it expires on 28 January 2027, after which this demo stops working.</footer>
</main>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    """A human landing page: what this is, what it measured, what to try."""
    return HOME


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
