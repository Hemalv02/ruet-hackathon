# Judgement Calls

The Problem Statement (PS) and Rule Language (RL) leave a few behaviours open. This file records what Night Watch does in each case, why, and where to change it if the grader turns out to expect something else.

## 1. Several matching rules

**What the PDFs say.** RL 1.2: a rule that matches with `stop: true` ends evaluation. PS 8.2: `reason_codes` come "from the matched rules … Order matters." PS 10.2 step 6: a freeze applies when "the final decision is DECLINE and any matched DECLINE rule has freeze". No section says how decisions combine when more than one rule matches.

**Organizer clarification (10 Dec, 8:31 PM).** The engine chooses the strictest decision, DECLINE > HOLD > APPROVE. `reason_codes` contains reasons only from matched rules whose decision is the winning decision.

**Organizer clarification (10 Dec, 9:06 PM).** Omit `NONE` whenever `reason_codes` contains another reason.

**What we do.**
- Decision: the most severe decision among the matched rules, DECLINE > HOLD > APPROVE.
- `reason_codes`: the reasons of the matched rules whose decision equals the winning decision, in evaluation order, without duplicates. `NONE` is dropped when any fraud family is present, and `["NONE"]` is used when nothing else remains.
- `matched_rules`: every matched rule id in evaluation order.
- No rule matched: the ruleset `default` decision, with `reason_codes` set to `[default.reason]`.

**Why.** Step 6's wording, "final decision" and "*any* matched DECLINE rule", implies that several rules with different decisions can match and that the outcome is a combination of them. Most-severe-wins is the usual way to combine fraud rules.

**Risk.** High. Night 0 never has two rules matching, so this is untested against the reference.

**Code.** `app/services/rule_engine.py`, `RuleEngine.run`.

## 2. Duplicate payload comparison

**What the PDFs say.** PS 6: a duplicate is the same event delivered again "(same `seq`, same payload)". PS 8.4: `PAYLOAD_MISMATCH` is returned when "A `seq` you already have arrives with a different payload."

**Organizer clarification (10 Dec, 8:31 PM).** A duplicate has the same `session_id`, `seq` and payload, except that `received_at` may differ.

**What we do.** We compare the canonical JSON of the declared request fields. Recursive normalization drops unrelated fields, including fields the request schema does not list for that event type. The comparison excludes `received_at` and distinguishes an absent optional memo from an explicit null.

**Why.** PS 7.2 says fields not listed in the request schema may appear and must be ignored. `LOGIN.amount` and `MFS_CASHOUT.device_id` are not listed, so `f.cust_amt_60m` effectively sums transfers and `f.dev_big_60m` effectively counts transfers, and direct `event.*` reads treat those fields as missing.

**Risk.** Medium. If the grader resends a duplicate with a different `received_at`, we answer `409 PAYLOAD_MISMATCH` where it may expect a replay.

**Code.** `app/schemas/events.py` `canonical_payload`, used in `app/services/decide.py` `_admit`.

## 3. `received_at` earlier than `ts`

**What the PDFs say.** PS 7.2: `received_at` is "Never earlier than `ts`".

**What we do.** `400 INVALID_FIELD`.

**Why.** PS 8.4 defines `INVALID_FIELD` as covering "an impossible value", and a `received_at` earlier than `ts` cannot happen.

**Risk.** Low.

**Code.** `app/services/validation.py` `EventValidator.validate`.

## 4. A `type` that is not a string

**What the PDFs say.** `UNKNOWN_TYPE`: "`type` is not one of the event types." `INVALID_FIELD`: "A field has the wrong type …".

**What we do.** A non-string `type` returns `INVALID_FIELD`. An unknown string returns `UNKNOWN_TYPE`. A missing or null `type` returns `MISSING_FIELD`.

**Risk.** Low.

**Code.** `app/services/validation.py` `EventValidator.validate`.

## 5. Other value checks treated as `INVALID_FIELD`

**What the PDFs say.** PS 8.4 lists examples only: "non-integer or non-positive amount, unknown rail, a malformed timestamp, and so on."

**What we do.** Each of these returns `400 INVALID_FIELD`:
- an empty `session_id`;
- `seq < 1`, or `ref_seq < 1`;
- a negative `balance`, `hold_capacity_per_hour`, `account_age_days`, `last_active_days` or `avg_monthly_out`, or a non-positive `gap_timeout_ms`;
- any enum value outside its published set: `rail`, `segment`, `age_band`, `entry_mode`, `verdict`, or a ruleset `default` decision or reason;
- a timestamp that is not exactly `YYYY-MM-DDTHH:MM:SS+06:00`, or that names an impossible date;
- a `first_seen` that is not a real date in `YYYY-MM-DD` form;
- a boolean where an integer is expected, since JSON booleans are not numbers, or a float such as `15000.0` where an integer is expected.

**Risk.** Low.

**Code.** `app/schemas/events.py` `EVENT_SPECS`, and `app/services/validation.py`.

## 6. Session and account invariants

**What the PDFs say.** PS 6 puts `SESSION_START` at seq 1 and `SESSION_END` at the final seq. PS 7.4 identifies the source account as the customer's own and an INTERNAL destination as another account in the night.

**What we do.** A start at another seq, duplicate account or customer entries in the opening config, incorrect ownership, and an INTERNAL self-transfer return `400 INVALID_FIELD`. A missing account returns `400 UNKNOWN_ACCOUNT`, checked before duplicate and stale-sequence checks like every other 400, including for a finished night reloaded for replay. After `SESSION_END`, a new higher seq returns `400 INVALID_FIELD`. Previously recorded responses remain replayable, and skipped lower sequences stay stale. None of these 400s consumes a sequence number.

**Risk.** Low.

**Code.** `app/services/validation.py` and `app/services/decide.py`.

## 7. Gap timeout clock

**What the PDFs say.** PS 6.2 and 7.7: `gap_timeout_ms` is "How long to wait for a missing event."

**What we do.**
- The clock for a missing seq starts when the first complete, valid event beyond it is admitted.
- When it expires, every missing seq up to the lowest buffered event is given up at once, and the buffered events are then processed.
- Each later hole uses the original arrival of the first buffered event that exposed it. Several holes in a single wave can expire together.
- The gap clock keeps running while the ordered worker waits for compilation.
- A later copy of a seq that was given up gets `409 STALE_SEQ`.

**Risk.** The PDFs give a wait per missing event and leave overlapping gap timers unspecified.

**Code.** `app/services/decide.py`, `_advance` and `_skip_gap`.

## 8. Ruleset compile time versus the 8 s limit

**What the PDFs say.** RL 1.8: answer `422 COMPILATION_FAILED` when a ruleset cannot be compiled. Compiling counts towards the 8 s limit of that request.

**What we do.**
- Admission resolves supported conditions and groups locally and can start shared model translation for other rules ahead of a ruleset's sequence turn.
- When that turn arrives, the worker settles the ruleset before processing any following events. A completed translation gets `ACK`. Failure or expiration of the compilation budget gets a replayable `422 COMPILATION_FAILED`.
- Near the deadline, the compiler can finalize a complete set of translations that pass required checks. Conflicting checked candidates leave a rule unsettled until a consensus resolves the difference.
- `COMPILE_WAIT_SECONDS` starts with the HTTP request and leaves time inside the response deadline to commit the result. After a failed start, the starting default applies. After a failed update, the last successful ruleset still applies. A late translation can help compile a future ruleset that uses the same text.

**Risk.** Slow or saturated providers can cause compilation failures, which the grader scores as failures.

**Code.** `app/services/decide.py`, `_process` and `_compile`.

## 9. A ruleset where only some rules compile

**What the PDFs say.** RL 1.8 treats compilation per ruleset.

**What we do.** The compiler prefers agreement between checked translations. A single checked translation can settle a rule when no other checked translation disagrees. When no translation passes every check, the compiler can correct outcome wording and map unsupported model keywords to `undefined.*`. Repaired candidates must pass required checks for recognized feature descriptions, explicit numeric boundaries, exact quoted values, and recognized group structure. Repaired candidates must agree and stay out of the cache. The ruleset fails if any enabled rule has no usable translation.

**Risk.** A translation that passes the checks can still misread wording the compiler cannot verify directly.

**Code.** `app/services/compiler/service.py`.

## 10. Words in a rule that the keyword table doesn't define

**What the PDFs say.** RL 1.6 item 5: a rule that mentions something the table does not define reads a missing fact.

**What we do.** The compiler maps such phrases to `undefined.<name>`. Recognized history descriptions with unpublished windows must use a missing fact. A model cannot substitute a published window in a fallback or cache hit. These values always read as missing and are omitted from `facts`.

**Code.** `app/services/compiler/prompt.py` mapping rule 4; `app/schemas/keywords.py` `is_echoed_fact`.

## 11. `event.*` paths outside the keyword table

**What the PDFs say.** RL 1.5: "Any field of the current event by its dotted path". RL 1.4: "Anything the keyword table does not define counts as missing."

**What we do.** Only the `event.*` keywords listed in RL 2 and applicable to the event type are readable. Other paths read as missing, including `event.seq`, `event.ts`, and the merchant category on a transfer.

**Risk.** Low. The desk "only uses what the keyword table defines".

**Code.** `app/services/facts.py` `FactService.value`.

## 12. `facts` on money events that skip the rule engine

**What the PDFs say.** PS 8.2: "Responses that did not reach the rule engine may omit `facts` or send `{}`."

**What we do.**
- Money-in events (step 1) leave `facts` out.
- Frozen-account and insufficient-funds declines (steps 2 and 3) also leave it out.
- When there are no compiled rules, after a failed `SESSION_START`, we send `facts: {}`.

## 13. Analyst verdicts on events we never processed

**What the PDFs say.** PS 10.4: a FRAUD verdict on a `TRANSFER` marks its payee as a fraudster "whatever you decided about that transfer".

**What we do.** The payee is marked only when the referenced transfer is in our history. A seq that was given up, never valid, still in the future, or not a transfer marks no one, because we don't know its payee.

**Code.** `app/services/bank.py` `BankService.analyst_verdict`.

## 14. Server-side failures

**What the PDFs say.** PS 5.1 counts out-of-contract replies and timeouts as failures.

**What we do.**
- An ordinary event that reaches `RESPONSE_DEADLINE_SECONDS` (7.5 s) without a result gets `503 {"error":"TIMEOUT"}`. It has no money, rule or verdict effect, but at its sequence turn it joins the history that later features read, also after a restart. A duplicate replays the same response.
- A processing or serialization failure can produce a replayable `500 {"error":"INTERNAL"}` in an initialized night. The journal records the reply without money effects, and the event joins history at its turn.
- A journal failure returns `503 {"error":"STORAGE_UNAVAILABLE"}` without applying the event. Controlled admission limits can also return errors before an event consumes its turn.

The grader counts these responses as failures.

**Code.** `app/services/decide.py` `handle` and `_drain`.

## 15. AI model selection

**What the PDFs say.** Any way of reading the rules is allowed (PS 2).

**What we do.**
- The fast stage asks for one `gpt-6.2-sol` sample by default. The default reasoning effort is medium for one rule and low for a batch of two to five. Batch results are matched by index and validated against their own text.
- The escalation stage uses `gpt-6.2-astra` at medium effort. A strong candidate can agree with another strong candidate or a checked fast candidate. Section 9 describes what happens when agreement is unavailable.
- The local ledger enforces three requests per rolling minute, 50 per rolling day, a 10,000-token-per-minute estimate, and a cumulative $10 spending cap for the service by default. Both models share that allowance. Local compilation and checked cache hits work independently of the provider limits.
- The repository verifies translations against deterministic samples and the published Night 0 rules. Live performance depends on the provider and its model configuration.

These are configurable through `RULE_FAST_MODEL`, `RULE_FAST_EFFORT`, `RULE_STRONG_MODEL` and `RULE_STRONG_EFFORT`.

**Code.** `app/settings.py`, `app/main.py`, `app/services/compiler/`.
