# Learning: the workflow engine, and why each choice beat the obvious one

Each entry: what is in the code, what it buys, and the alternative that was rejected.
The interview version is the last section.

## 1. Verify the signature before anything else, with a constant-time compare

**In code:** `verify_signature()` recomputes `sha256=` + HMAC over the raw body and
compares with `hmac.compare_digest`.

**Why:** the webhook URL is public; the signature is the only thing that says the request
came from the provider. A normal `==` comparison leaks timing information that lets an
attacker guess a valid signature byte by byte. `compare_digest` does not.

**Why not:** verifying inside the handler after parsing (you have already trusted the
body), or trusting an IP allowlist (providers change ranges). **Interview question:** "how
do you know the request is really from WhatsApp?" The HMAC, over the raw bytes, before
any parsing.

## 2. Deduplicate on the provider's own id, not on a hash of the body

**In code:** `webhook_receipts (provider, event_id)` unique.

**Why:** WhatsApp retries with the same `message.id`. A body hash would treat a
legitimate second message with identical text as a duplicate and silently drop it.

**Why not:** content hashing (drops real messages), or in-memory dedupe (lost on restart).
**Interview question:** "what if the customer sends the same text twice?" Two ids, two
runs. That is correct.

## 3. Acknowledge only after the event is durable

**In code:** the handler persists the receipt, the run and its steps in one transaction,
then returns 200.

**Why:** the provider's retry policy is driven by your status code and latency. If you do
the LLM and CRM calls inline, a slow dependency turns into a timeout, the provider
retries, and you get the duplicate you were trying to avoid. Committing first makes the
retry cheap and the work reliable.

**Why not:** 200 immediately then process in a background thread (the process can die
with the work unrecorded). **Interview question:** "what does your 200 mean?" Exactly one
thing: the event and its steps are on disk.

## 4. Order steps by predecessor success, not by a delay

**In code:** `claim_step()` only takes a step whose lower `ordinal` steps are all
`SUCCEEDED`.

**Why:** a sleep is a guess about how long the previous step takes. Gating on recorded
state is exact, and it survives restarts.

**Why not:** a single "process" function that does all three things (one failure loses all
progress), or a scheduler with fixed intervals. **Interview question:** "what if the CRM
call is slow?" Only that step waits; nothing downstream runs early.

## 5. Three error kinds, because they need three behaviours

**In code:** `TransientError` (retry), `PermanentError` (dead-letter), `AmbiguousError`
(reconcile).

**Why:** retrying a 400 is pointless and hides the bug; not retrying a 503 loses work; and
a timeout is neither - you do not know whether the write landed. Treating all three the
same is how systems either duplicate writes or give up on blips.

**Why not:** retry everything N times (duplicates), or never retry (fragile).
**Interview question:** "the CRM call times out. What happens?" The step parks at
`NEEDS_RECONCILIATION`; a lookup asks the CRM whether the deal exists; if it does, record
it as done, if not, retry.

## 6. Idempotency by key at the CRM, not by checking first

**In code:** `crm_deals.external_key` unique, `insert ... on conflict do nothing`, then
read the existing row.

**Why:** check-then-insert is a race, and here it spans a network boundary. The unique key
is decided by the database, so a retry cannot create a second deal even if two workers run
at once.

**Why not:** `SELECT` before `INSERT` (racy), or "we only call it once" (you cannot promise
that). **Interview question:** "prove a retry cannot duplicate the deal." The second insert
violates a unique constraint; the code returns the existing id.

## 7. Jittered exponential backoff with a cap and a dead-letter

**In code:** 1s doubling to a 60s cap, jitter, five attempts, then `DEAD`.

**Why:** many workers failing on the same dependency retry in lockstep without jitter, so
the dependency stays down. The cap keeps a step from waiting forever; the dead-letter makes
a permanently failing step visible instead of invisible.

**Why not:** fixed interval (herd), infinite retries (poison message), no dead-letter
(failures disappear). **Interview question:** "what happens after five failures?" The run is
`DEAD`, the audit has every attempt, nothing is silently dropped.

## 8. Rate limiting in Postgres, spent before persisting

**In code:** a token bucket row per provider and per sender, refilled from elapsed time
inside the same transaction that spends it; the webhook spends before writing.

**Why:** an in-process limiter lets two workers each spend the same allowance, so the real
rate is N times the configured one. Spending before persisting means a throttled request
leaves no trace, so the provider's retry is the only copy - the alternative (persist, then
429) creates the duplicate the limiter was supposed to prevent.

**Why not:** a middleware counter per process, or Redis (another system to operate for
something the database already does atomically). **Interview question:** "why 429 and not
drop?" A 429 tells the provider to retry; dropping loses the message.

## 9. n8n for the integration, Python for the invariants

**In code:** `workflows/whatsapp_to_crm.json` receives the webhook, signs the payload,
calls the engine, and triggers the runner. The engine owns receipts, steps, retries and the
audit.

**Why:** the role names n8n, and n8n is good at the part this project is about - gluing
services together with a visible flow. But n8n cannot give you a unique constraint or a
transactional audit. Putting the durable half in code and the wiring in n8n is the split a
real team would use.

**Why not:** all-in-n8n (no invariants, hard to test), or all-in-Python (does not show the
tool the employer asked for, and hand-rolls what n8n does well). **Interview question:** "why
not do the whole thing in n8n?" Because the guarantees this project is about are database
guarantees.

## 10. Audit replay is not retry

**In code:** the audit log records what happened, in order, per run; replay reconstructs
state from it.

**Why:** replaying a log to answer "what did we do to this customer" is safe. Replaying it
to re-execute side effects is not - it would send again. Keeping the two ideas separate
prevents a well-meaning "just replay it" from becoming a duplicate.

**Why not:** one endpoint called "replay" that re-runs the workflow (an incident waiting to
happen). **Interview question:** "can you replay a run?" Yes for state and forensics; no for
side effects, and the API says so.

## What to say out loud

"The webhook does one thing: it makes the event durable and returns. Everything else is a
worker that can crash and resume, every duplicate is absorbed by a key, every failure is
classified as retry, dead, or ask-the-CRM, and the audit log is what lets me prove it."
