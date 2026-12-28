"""Ingest and step execution.

Ordering rule (D5): the webhook handler verifies the signature, persists the event
once and enqueues its steps in one transaction, and only then returns 200. No
classifier and no CRM call happens inside the request.
"""
from __future__ import annotations

import hashlib
import hmac
import random
import time
from dataclasses import dataclass

from psycopg.types.json import Jsonb

from .adapters import AmbiguousError, Classifier, Crm, PermanentError, TransientError

STEPS = ("classify", "crm_contact", "crm_deal")
MAX_ATTEMPTS = 5
BASE_DELAY_SECONDS = 1.0
MAX_DELAY_SECONDS = 60.0


class InvalidSignature(Exception):
    pass


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify_signature(secret: str, body: bytes, header: str | None) -> None:
    if not header or not hmac.compare_digest(sign(secret, body), header):
        raise InvalidSignature("bad signature")


def normalize_whatsapp(payload: dict) -> list[dict]:
    """WhatsApp Cloud API shape: entry[].changes[].value.messages[]."""
    events = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for message in value.get("messages", []):
                text = (message.get("text") or {}).get("body") or ""
                events.append({
                    "event_id": message.get("id"),
                    "from": message.get("from"),
                    "text": text,
                    "timestamp": message.get("timestamp"),
                    "type": message.get("type"),
                })
    return [e for e in events if e["event_id"]]


def audit(conn, aggregate_type: str, aggregate_id, event_type: str,
          actor_type: str, actor_id: str, payload: dict) -> None:
    seq = conn.execute(
        "select coalesce(max(seq), 0) + 1 as s from audit_events "
        "where aggregate_type = %s and aggregate_id = %s", (aggregate_type, aggregate_id),
    ).fetchone()["s"]
    conn.execute(
        "insert into audit_events (aggregate_type, aggregate_id, seq, event_type, actor_type, "
        "actor_id, payload) values (%s,%s,%s,%s,%s,%s,%s)",
        (aggregate_type, aggregate_id, seq, event_type, actor_type, actor_id, Jsonb(payload)),
    )


@dataclass
class IngestResult:
    accepted: int
    duplicates: int
    run_ids: list[str]


class InvalidToken(Exception):
    pass


def verify_caller(secret: str, raw_body: bytes, signature: str | None,
                  token: str | None, service_token: str | None) -> None:
    """Two callers, two proofs.

    A provider calls this endpoint directly and signs the body (HMAC). An internal
    orchestrator (n8n) calls it from inside the deployment and presents a service
    token. Both are refused when the proof is missing or wrong.
    """
    if service_token and token and hmac.compare_digest(token, service_token):
        return
    verify_signature(secret, raw_body, signature)


def ingest(conn, provider: str, payload: dict, raw_body: bytes,
           signature: str | None, secret: str, token: str | None = None,
           service_token: str | None = None) -> IngestResult:
    verify_caller(secret, raw_body, signature, token, service_token)
    events = normalize_whatsapp(payload)
    run_ids, duplicates = [], 0
    with conn.transaction():
        for event in events:
            receipt = conn.execute(
                "insert into webhook_receipts (provider, event_id, payload) "
                "values (%s,%s,%s) on conflict (provider, event_id) do nothing returning id",
                (provider, event["event_id"], Jsonb(event)),
            ).fetchone()
            if receipt is None:
                duplicates += 1
                continue
            run = conn.execute(
                "insert into workflow_runs (receipt_id, context) values (%s,%s) "
                "returning id", (receipt["id"], Jsonb({"text": event["text"],
                                                       "from": event["from"]})),
            ).fetchone()
            for ordinal, step in enumerate(STEPS):
                conn.execute(
                    "insert into workflow_steps (run_id, step_name, ordinal) values (%s,%s,%s)",
                    (run["id"], step, ordinal),
                )
            audit(conn, "run", run["id"], "RUN_CREATED", "system", "webhook",
                  {"provider": provider, "event_id": event["event_id"]})
            run_ids.append(str(run["id"]))
    return IngestResult(accepted=len(run_ids), duplicates=duplicates, run_ids=run_ids)


def claim_step(conn, run_id=None):
    """Claim one due step whose predecessors have succeeded."""
    sql = """
        update workflow_steps s set status = 'RUNNING', attempts = s.attempts + 1
        where s.id = (
            select s2.id from workflow_steps s2
            where s2.status in ('PENDING','RETRY_WAIT')
              and s2.next_attempt_at <= now()
              and not exists (
                  select 1 from workflow_steps p
                  where p.run_id = s2.run_id and p.ordinal < s2.ordinal
                    and p.status <> 'SUCCEEDED')
              and (%(run_id)s::uuid is null or s2.run_id = %(run_id)s::uuid)
            order by s2.run_id, s2.ordinal
            for update skip locked limit 1)
        returning s.*
    """
    with conn.transaction():
        return conn.execute(sql, {"run_id": run_id}).fetchone()


def backoff_seconds(attempt: int) -> float:
    delay = min(MAX_DELAY_SECONDS, BASE_DELAY_SECONDS * (2 ** (attempt - 1)))
    return delay * (0.5 + random.random() / 2)  # jittered, same order of magnitude


def run_step(conn, step, classifier: Classifier, crm: Crm) -> dict:
    started = time.monotonic()
    run = conn.execute("select * from workflow_runs where id = %s", (step["run_id"],)).fetchone()
    context = run["context"]
    key = f"{run['id']}:{step['step_name']}"
    try:
        if step["step_name"] == "classify":
            intent = classifier.classify(context.get("text", ""))
            output = {"intent": intent}
        elif step["step_name"] == "crm_contact":
            contact_id = crm.upsert_contact(f"contact:{context.get('from')}",
                                            context.get("from"), None)
            output = {"contact_id": contact_id}
        elif step["step_name"] == "crm_deal":
            contact = conn.execute(
                "select output from workflow_steps where run_id = %s and step_name = 'crm_contact'",
                (run["id"],)).fetchone()["output"]
            intent = conn.execute(
                "select output from workflow_steps where run_id = %s and step_name = 'classify'",
                (run["id"],)).fetchone()["output"]
            deal_id = crm.create_deal(contact["contact_id"], key,
                                      "new", intent.get("intent", "other"))
            output = {"deal_id": deal_id}
        else:
            raise PermanentError(f"unknown step {step['step_name']}")
    except TransientError as exc:
        return _fail(conn, step, started, "FAILED", exc)
    except AmbiguousError as exc:
        return _fail(conn, step, started, "TIMEOUT", exc, ambiguous=True)
    except PermanentError as exc:
        return _fail(conn, step, started, "FAILED", exc, retryable=False)

    duration = int((time.monotonic() - started) * 1000)
    with conn.transaction():
        conn.execute("update workflow_steps set status = 'SUCCEEDED', output = %s, "
                     "last_error = null where id = %s", (Jsonb(output), step["id"]))
        conn.execute(
            "insert into step_attempts (step_id, attempt, outcome, duration_ms, finished_at) "
            "values (%s,%s,'SUCCEEDED',%s, now())", (step["id"], step["attempts"], duration))
        audit(conn, "run", step["run_id"], f"STEP_{step['step_name'].upper()}_SUCCEEDED",
              "system", "worker", {"step_id": str(step["id"]), "output": output})
        _refresh_run(conn, step["run_id"])
    return {"step": step["step_name"], "status": "SUCCEEDED", "output": output}


def _fail(conn, step, started, outcome, exc, retryable=True, ambiguous=False):
    duration = int((time.monotonic() - started) * 1000)
    with conn.transaction():
        if ambiguous:
            conn.execute("update workflow_steps set status = 'NEEDS_RECONCILIATION', "
                         "last_error = %s where id = %s", (str(exc), step["id"]))
        elif not retryable or step["attempts"] >= MAX_ATTEMPTS:
            conn.execute("update workflow_steps set status = 'DEAD', last_error = %s "
                         "where id = %s", (str(exc), step["id"]))
        else:
            delay = backoff_seconds(step["attempts"])
            conn.execute(
                "update workflow_steps set status = 'RETRY_WAIT', last_error = %s, "
                "next_attempt_at = now() + make_interval(secs => %s) where id = %s",
                (str(exc), delay, step["id"]))
        conn.execute(
            "insert into step_attempts (step_id, attempt, outcome, error, duration_ms, finished_at) "
            "values (%s,%s,%s,%s,%s, now())",
            (step["id"], step["attempts"], outcome, str(exc), duration))
        audit(conn, "run", step["run_id"], f"STEP_{step['step_name'].upper()}_{outcome}",
              "system", "worker", {"step_id": str(step["id"]), "error": str(exc)})
        _refresh_run(conn, step["run_id"])
    return {"step": step["step_name"], "status": outcome, "error": str(exc)}


def _refresh_run(conn, run_id) -> None:
    rows = conn.execute("select status from workflow_steps where run_id = %s", (run_id,)).fetchall()
    statuses = {r["status"] for r in rows}
    if "DEAD" in statuses:
        status = "DEAD"
    elif "NEEDS_RECONCILIATION" in statuses:
        status = "FAILED"
    elif statuses == {"SUCCEEDED"}:
        status = "SUCCEEDED"
    elif statuses & {"RUNNING", "RETRY_WAIT"}:
        status = "RUNNING"
    else:
        status = "PENDING"
    conn.execute("update workflow_runs set status = %s, updated_at = now() where id = %s",
                 (status, run_id))


def resolve_reconciliation(conn, step_id, landed: bool, output: dict | None = None) -> dict:
    """A timed-out call is not retried blindly: ask the CRM whether it landed."""
    step = conn.execute("select * from workflow_steps where id = %s", (step_id,)).fetchone()
    if step is None or step["status"] != "NEEDS_RECONCILIATION":
        raise ValueError("step is not awaiting reconciliation")
    with conn.transaction():
        if landed:
            conn.execute("update workflow_steps set status = 'SUCCEEDED', output = %s "
                         "where id = %s", (Jsonb(output or {}), step_id))
            event = "STEP_RECONCILED_LANDED"
        else:
            conn.execute("update workflow_steps set status = 'RETRY_WAIT', "
                         "next_attempt_at = now() where id = %s", (step_id,))
            event = "STEP_RECONCILED_NOT_LANDED"
        audit(conn, "run", step["run_id"], event, "human", "reconciler",
              {"step_id": str(step_id)})
        _refresh_run(conn, step["run_id"])
    return {"step_id": str(step_id), "landed": landed}
