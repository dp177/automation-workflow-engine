# WhatsApp-to-CRM workflow engine

The automation half of a customer conversation: an inbound WhatsApp message becomes a
classified intent, a CRM contact and one deal, with retries that cannot duplicate the
deal and an audit log that can be replayed.

Built to the design review in the sibling project
(`evidence-grounded-support-agent/docs/design-review.md`), decisions D1-D10.

## Run it

```bash
pip install -r requirements.txt
python3 -m pytest tests -q
```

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

- **n8n is not wired in yet** (decision D6). The steps run in Python today; the next
  commit moves step orchestration into a self-hosted n8n workflow that calls this engine
  for the durable parts.
- **No HTTP surface.** `ingest()` is called directly by the tests.
- **No rate limiting and no outbound sending.** The CRM is a local Postgres adapter
  standing in for HubSpot-style webhooks, so nothing leaves the machine.
