# WhatsApp-to-CRM workflow engine

The automation half of a customer conversation: an inbound WhatsApp message becomes a
classified intent, a CRM contact and one deal, with retries that cannot duplicate the
deal and an audit log that can be replayed.

Built to the design review in the sibling project
(`evidence-grounded-support-agent/docs/design-review.md`), decisions D1-D10.

## Run it

```bash
pip install -r requirements.txt
python3 -m pytest tests -q          # 15 tests, real PostgreSQL 16, no install
WORKFLOW_DSN=postgresql://... WHATSAPP_APP_SECRET=... \
  uvicorn engine.api:app --port 8000
```

| Endpoint | Purpose |
| --- | --- |
| `POST /webhooks/whatsapp` | WhatsApp Cloud API webhook; HMAC-verified, deduped, 200 only after the event is durable |
| `POST /drain` | run the worker inline (the demo has no background process) |
| `GET /runs/{id}` | run status plus every step's state and output |
| `GET /audit/{id}` | the append-only event log for that run |
| `POST /reconcile/{step_id}` | resolve a timed-out call: did it land or not |

## Rate limits

A Postgres token bucket per provider and per sender, refilled from elapsed time
inside the same transaction that spends it. The webhook spends allowance *before*
writing anything, so a throttled request leaves no trace and the provider's retry is
the only copy of the message. An in-process limiter would let two workers each spend
the same allowance, and a 429 that had already written a row would create the
duplicate it was meant to prevent.

Tests start an embedded PostgreSQL 16 (`pgserver`), so there is no server to install.
`WORKFLOW_DSN` points the engine at a normal PostgreSQL instance.

## Ordering rule

```
webhook -> verify signature -> persist receipt once -> enqueue steps -> 200
```

No classification and no CRM call happens inside the request (decision D5). A slow
request is indistinguishable from a lost one, so the provider retries it; doing the work
later, from a durable row, is what makes at-least-once delivery survivable.

## State machines

```
run:   PENDING -> RUNNING -> SUCCEEDED | FAILED | DEAD

step:  PENDING -> RUNNING -> SUCCEEDED
                       -> RETRY_WAIT -> RUNNING        (transient failure)
                       -> DEAD                          (permanent, or 5 attempts)
                       -> NEEDS_RECONCILIATION          (timeout: did it land?)
```

A timeout is not a retry. `resolve_reconciliation(landed=True)` records the call that
actually landed; `landed=False` puts the step back in the queue.

## What the tests prove

| Test | What it proves |
| --- | --- |
| bad signature | The request is rejected before anything is written |
| duplicate delivery | The provider's message id is the dedup key: one receipt, one run, three steps |
| clean message | classify -> contact -> deal run in order; run ends SUCCEEDED with one deal |
| transient failure | The step waits with a bounded jittered backoff, retries, and the deal is still created once |
| timeout | The step stops at NEEDS_RECONCILIATION, nothing is retried blindly, and a landed call is recorded without a second deal |
| permanent error | The step dead-letters on the first attempt and the run goes DEAD |
| redelivery after success | The provider retrying the same message creates no second deal and no new run |
| audit log | Append-only at the database level, contiguously sequenced |

## Not built yet

- **n8n is written but not yet proven here** (decision D6). `workflows/whatsapp_to_crm.json`
  is the workflow (webhook -> HMAC sign -> signed ingest with retries -> IF accepted ->
  drain, with a duplicate branch) and `scripts/n8n_integration.py` starts the engine and a
  local n8n, posts to n8n's webhook rather than the engine's, and asserts the run reaches
  SUCCEEDED with one deal. The local n8n install did not finish in the sandbox session, so
  that script has not produced a green run yet. It is not claimed as working until it does.
- **No rate limiting and no outbound sending.** The CRM is a local Postgres adapter
  standing in for HubSpot-style webhooks, so nothing leaves the machine.
