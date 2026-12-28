"""One command that shows the whole workflow: webhook in, one deal out, audit trail.

    python3 scripts/demo_workflow.py
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pgserver  # noqa: E402

data = pathlib.Path(tempfile.mkdtemp(prefix="demo-wf-pg-"))
os.environ["WORKFLOW_DSN"] = pgserver.get_server(data).get_uri()

from engine import service  # noqa: E402
from engine.adapters import Crm, KeywordClassifier  # noqa: E402
from engine.db import apply_schema, connect, truncate_all  # noqa: E402

SECRET = "demo-secret"
conn = connect()
apply_schema(conn)
truncate_all(conn)

def payload(msg_id="wamid.demo.1", text="I would like a refund for order 4471"):
    return {"entry": [{"changes": [{"value": {"messages": [
        {"id": msg_id, "from": "919812345678", "type": "text",
         "text": {"body": text}, "timestamp": "1"}]}}]}]}

body = payload()
raw = json.dumps(body).encode()

print("1. signed webhook accepted:", service.ingest(
    conn, "whatsapp", body, raw, service.sign(SECRET, raw), SECRET))
print("2. the same message redelivered:", service.ingest(
    conn, "whatsapp", body, raw, service.sign(SECRET, raw), SECRET))
print("3. an unsigned request is refused:")
try:
    service.ingest(conn, "whatsapp", body, raw, "sha256=00", SECRET)
except service.InvalidSignature as exc:
    print("   ", exc)

print("4. running the steps in order:")
crm = Crm(conn)
while True:
    step = service.claim_step(conn)
    if step is None:
        break
    out = service.run_step(conn, step, KeywordClassifier(), crm)
    print("   ", out["step"], "->", out["status"])

run = conn.execute("select id, status from workflow_runs").fetchone()
print(f"\nrun {run['id']} -> {run['status']}")
print("steps:", [(r["step_name"], r["status"], r["attempts"]) for r in
                 conn.execute("select * from workflow_steps order by ordinal").fetchall()])
print("crm contacts:", conn.execute("select count(*) as n from crm_contacts").fetchone()["n"],
      " deals:", conn.execute("select count(*) as n from crm_deals").fetchone()["n"])

print("\naudit trail:")
for r in conn.execute("select aggregate_id, seq, event_type, actor_type "
                      "from audit_events order by id").fetchall():
    print(f"  {str(r['aggregate_id'])[:8]} {r['seq']:>2}  {r['event_type']:24} {r['actor_type']}")
