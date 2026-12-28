import json

import pytest

from engine import service
from engine.adapters import AmbiguousError, Crm, KeywordClassifier, PermanentError, TransientError

SECRET = "test-secret"


def payload(msg_id="wamid.1", text="I want a refund for order 1234", sender="91999"):
    return {"entry": [{"changes": [{"value": {"messages": [
        {"id": msg_id, "from": sender, "type": "text", "text": {"body": text},
         "timestamp": "1"}]}}]}]}


def deliver(conn, body=None, msg_id="wamid.1", text="I want a refund for order 1234"):
    body = body or payload(msg_id, text)
    raw = json.dumps(body).encode()
    return service.ingest(conn, "whatsapp", body, raw, service.sign(SECRET, raw), SECRET)


class FlakyCrm(Crm):
    """Fails the next N calls with the given error class, then delegates."""

    def __init__(self, conn, error=None, times=0, on_step="create_deal", land_first=False):
        super().__init__(conn)
        self.error, self.times, self.on_step = error, times, on_step
        self.land_first = land_first
        self.calls = 0

    def create_deal(self, *args, **kwargs):
        self.calls += 1
        if self.on_step == "create_deal" and self.times > 0:
            self.times -= 1
            if self.land_first:
                # the write reached the CRM but the response never came back
                super().create_deal(*args, **kwargs)
            raise self.error("simulated")
        return super().create_deal(*args, **kwargs)


def drain(conn, crm, limit=10):
    results = []
    for _ in range(limit):
        step = service.claim_step(conn)
        if step is None:
            break
        results.append(service.run_step(conn, step, KeywordClassifier(), crm))
    return results


def test_a_bad_signature_is_rejected_and_nothing_is_persisted(conn):
    body = payload()
    raw = json.dumps(body).encode()
    with pytest.raises(service.InvalidSignature):
        service.ingest(conn, "whatsapp", body, raw, "sha256=deadbeef", SECRET)
    assert conn.execute("select count(*) as n from webhook_receipts").fetchone()["n"] == 0


def test_duplicate_delivery_creates_one_run(conn):
    first = deliver(conn)
    second = deliver(conn)
    assert (first.accepted, first.duplicates) == (1, 0)
    assert (second.accepted, second.duplicates) == (0, 1)
    assert conn.execute("select count(*) as n from workflow_runs").fetchone()["n"] == 1
    assert conn.execute("select count(*) as n from workflow_steps").fetchone()["n"] == 3


def test_a_clean_message_runs_all_three_steps_in_order(conn):
    deliver(conn)
    results = drain(conn, Crm(conn))
    assert [r["step"] for r in results] == ["classify", "crm_contact", "crm_deal"]
    run = conn.execute("select * from workflow_runs").fetchone()
    assert run["status"] == "SUCCEEDED"
    assert conn.execute("select count(*) as n from crm_deals").fetchone()["n"] == 1
    intent = conn.execute("select output from workflow_steps where step_name = 'classify'").fetchone()
    assert intent["output"]["intent"] == "refund_request"


def test_a_transient_failure_waits_then_succeeds_without_duplicating_the_deal(conn):
    deliver(conn)
    crm = FlakyCrm(conn, TransientError, times=1)
    first = drain(conn, crm, limit=2)          # classify, contact
    assert [r["status"] for r in first] == ["SUCCEEDED", "SUCCEEDED"]
    deal = service.claim_step(conn)
    assert deal["step_name"] == "crm_deal"
    failed = service.run_step(conn, deal, KeywordClassifier(), crm)
    assert failed["status"] == "FAILED"
    step = conn.execute("select * from workflow_steps where step_name = 'crm_deal'").fetchone()
    assert step["status"] == "RETRY_WAIT" and step["attempts"] == 1
    delay = conn.execute(
        "select extract(epoch from (next_attempt_at - now())) as s from workflow_steps "
        "where step_name = 'crm_deal'").fetchone()["s"]
    assert 0 < delay <= service.MAX_DELAY_SECONDS

    conn.execute("update workflow_steps set next_attempt_at = now() where step_name = 'crm_deal'")
    retry = service.claim_step(conn)
    assert retry["step_name"] == "crm_deal" and retry["attempts"] == 2
    assert service.run_step(conn, retry, KeywordClassifier(), crm)["status"] == "SUCCEEDED"
    assert conn.execute("select count(*) as n from crm_deals").fetchone()["n"] == 1
    attempts = conn.execute("select outcome from step_attempts where step_id = %s order by id",
                            (retry["id"],)).fetchall()
    assert [a["outcome"] for a in attempts] == ["FAILED", "SUCCEEDED"]


def test_a_timeout_needs_reconciliation_and_a_landed_call_is_not_retried(conn):
    deliver(conn)
    crm = FlakyCrm(conn, AmbiguousError, times=1, land_first=True)
    drain(conn, crm, limit=2)
    step = service.claim_step(conn)
    out = service.run_step(conn, step, KeywordClassifier(), crm)
    assert out["status"] == "TIMEOUT"
    assert conn.execute("select status from workflow_steps where step_name = 'crm_deal'"
                        ).fetchone()["status"] == "NEEDS_RECONCILIATION"
    assert conn.execute("select status from workflow_runs").fetchone()["status"] == "FAILED"
    assert service.claim_step(conn) is None          # nothing is blindly retried

    deal_id = conn.execute("select id from crm_deals").fetchone()["id"]
    service.resolve_reconciliation(conn, step["id"], landed=True, output={"deal_id": str(deal_id)})
    assert conn.execute("select status from workflow_steps where step_name = 'crm_deal'"
                        ).fetchone()["status"] == "SUCCEEDED"
    assert conn.execute("select count(*) as n from crm_deals").fetchone()["n"] == 1
    assert conn.execute("select status from workflow_runs").fetchone()["status"] == "SUCCEEDED"


def test_a_permanent_error_dead_letters_without_retrying(conn):
    deliver(conn)
    crm = FlakyCrm(conn, PermanentError, times=1)
    drain(conn, crm, limit=2)
    step = service.claim_step(conn)
    service.run_step(conn, step, KeywordClassifier(), crm)
    row = conn.execute("select * from workflow_steps where step_name = 'crm_deal'").fetchone()
    assert row["status"] == "DEAD" and row["attempts"] == 1
    assert conn.execute("select status from workflow_runs").fetchone()["status"] == "DEAD"
    assert service.claim_step(conn) is None


def test_redelivery_after_success_creates_no_second_deal(conn):
    deliver(conn)
    drain(conn, Crm(conn))
    deliver(conn)                      # provider retries the same message id
    assert drain(conn, Crm(conn)) == []
    assert conn.execute("select count(*) as n from crm_deals").fetchone()["n"] == 1
    assert conn.execute("select count(*) as n from audit_events").fetchone()["n"] == 4


def test_the_audit_log_is_append_only(conn):
    deliver(conn)
    drain(conn, Crm(conn))
    rows = conn.execute("select seq, event_type from audit_events order by seq").fetchall()
    assert [r["seq"] for r in rows] == [1, 2, 3, 4]
    with pytest.raises(Exception):
        conn.execute("delete from audit_events")
