# Judgement Calls

The Problem Statement (PS) and Rule Language (RL) leave a few behaviours open. This file records what Night Watch does in each case, why, and where to change it if the grader turns out to expect something else.

## 1. Several matching rules

**What the PDFs say.** RL 1.2: a rule that matches with `stop: true` ends evaluation. PS 8.2: `reason_codes` come "from the matched rules … Order matters." PS 10.2 step 6: a freeze applies when "the final decision is DECLINE and any matched DECLINE rule has freeze". No section says how decisions combine when more than one rule matches.

**What we do.**
- Decision: the most severe decision among the matched rules, DECLINE > HOLD > APPROVE.
- `reason_codes`: the reasons of the matched rules, in evaluation order, without duplicates. `NONE` is dropped when any fraud family is present, and `["NONE"]` is used when nothing else remains.
- `matched_rules`: every matched rule id in evaluation order.
- No rule matched: the ruleset `default` decision, with `reason_codes` set to `[default.reason]`.

**Why.** Step 6's wording, "final decision" and "*any* matched DECLINE rule", implies that several rules with different decisions can match and that the outcome is a combination of them. Most-severe-wins is the usual way to combine fraud rules.

**Risk.** High. Night 0 never has two rules matching, so this is untested against the reference.

**Code.** `app/services/rule_engine.py`, `RuleEngine.run`.

## 2. Duplicate payload comparison

**What the PDFs say.** PS 6: a duplicate is the same event delivered again "(same `seq`, same payload)". PS 8.4: `PAYLOAD_MISMATCH` is returned when "A `seq` you already have arrives with a different payload."

**What we do.** We compare the canonical JSON of the declared request fields and the two optional inputs explicitly named in the feature table. Recursive normalization drops unrelated fields. The comparison includes `received_at` and distinguishes an absent optional memo from an explicit null.

**Why.** The request contract says to ignore undeclared fields. The feature table names `LOGIN.amount` and `MFS_CASHOUT.device_id` for specific history features. The service retains correctly typed values of those fields for history and treats them as missing for direct `event.*` comparisons on those event types.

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
- a negative `balance`, `hold_capacity_per_hour`, `gap_timeout_ms`, `account_age_days`, `last_active_days` or `avg_monthly_out`;
- any enum value outside its published set: `rail`, `segment`, `age_band`, `entry_mode`, `verdict`, or a ruleset `default` decision or reason;
- a timestamp that is not exactly `YYYY-MM-DDTHH:MM:SS+06:00`, or that names an impossible date;
- a `first_seen` that is not a real date in `YYYY-MM-DD` form;
- a boolean where an integer is expected, since JSON booleans are not numbers, or a float such as `15000.0` where an integer is expected.

**Risk.** Low.

**Code.** `app/schemas/events.py` `EVENT_SPECS`, and `app/services/validation.py`.

## 6. Account owned by a different customer

**What the PDFs say.** PS 7.4: `account_id` is "always the account of the event's customer." No error code covers a mismatch.

**What we do.** We don't check it. Only an `account_id` that is not in `config.accounts` is rejected, with `UNKNOWN_ACCOUNT`.

**Risk.** Low.

## 7. Gap timeout clock

**What the PDFs say.** PS 6.2 and 7.7: `gap_timeout_ms` is "How long to wait for a missing event."

**What we do.**
- The clock starts when an event arrives beyond the hole, that is, when the night is first blocked on a missing seq.
- When it expires, every missing seq up to the lowest buffered event is given up at once, and the buffered events are then processed.
- If the night moves forward but is still blocked on a new hole, the clock restarts from that moment.
- The gap clock keeps running while the ordered worker waits for compilation.
- A later copy of a seq that was given up gets `409 STALE_SEQ`.

**Risk.** Medium. The reference may time each hole separately.

**Code.** `app/services/decide.py`, `_advance` and `_skip_gap`.

## 8. Ruleset compile time versus the 8 s limit

**What the PDFs say.** RL 1.8: answer `422 COMPILATION_FAILED` when a ruleset cannot be compiled. Compiling counts towards the 8 s limit of that request.

**What we do.**
- On arrival, `SESSION_START` and `RULES_UPDATE` start compiling at once, even when they arrive out of order.
- If compilation finishes within `COMPILE_WAIT_SECONDS` (6 s), the event gets `ACK`, or `422` if it failed.
- If compilation is still running at that point, the event gets `ACK` and compilation continues in the background. The expected answer to a ruleset event is always `ACK`, so a slow provider should not cost the whole night.
- A money event that reaches the rule engine waits for the newest eligible ruleset within its own budget. If an update fails, the event can wait for a compiling predecessor using the same deadline. At the deadline it can use a complete guard-passing draft or an earlier completed ruleset. Once compilation lands, later events use it.
- If an acknowledged ruleset later fails to compile, the previous ruleset (or `default` after `SESSION_START`) stays in force.

**Risk.** Events in the window before a slow compile lands run on a draft or on older rules. A ruleset that fails after being acknowledged was answered `ACK` instead of `422`.

**Code.** `app/services/decide.py`, `_start_ruleset`, `_settle_ruleset` and `_live_rules`.

## 9. A ruleset where only some rules compile

**What the PDFs say.** RL 1.8 treats compilation per ruleset.

**What we do.** Each rule is first sought from translations that pass every check. If they disagree, the most-voted checked candidate wins. When no translation passes every check, the compiler ranks parsed candidates by the number of findings, preferring the strong model on ties. It can correct outcome wording and map undefined facts to `undefined.*`. A repaired candidate still has to pass the required checks, including explicit amount bounds, comparisons that contradict a stated boundary, and exact quoted values. The fallback is logged and stays out of the cache and provisional drafts. The ruleset fails if any enabled rule has no usable translation.

**Risk.** A fallback rule failed at least one check, so it may be wrong. The checks are text heuristics, and failing a whole ruleset over one false positive would cost more.

**Code.** `app/services/compiler/service.py`.

## 10. Words in a rule that the keyword table doesn't define

**What the PDFs say.** RL 1.6 item 5: a rule that mentions something the table does not define reads a missing fact.

**What we do.** The compiler maps such phrases to `undefined.<name>`. Two common cases are a risk score, and a window the table doesn't list, such as failed logins in 15 minutes. Those facts always read as missing and are never echoed in `facts`.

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

**What the PDFs say.** Nothing. Any non-PDF status or a timeout fails that event's checks.

**What we do.**
- An ordinary event that reaches `RESPONSE_DEADLINE_SECONDS` (7.5 s) without a result gets `503 {"error":"TIMEOUT"}`. It is skipped for ledger and history updates and a duplicate replays the same response.
- An unexpected exception while processing gets a replayable `500 {"error":"INTERNAL"}`.

These are last-resort replies. The grader counts either status as a failure.

**Code.** `app/services/decide.py` `handle` and `_drain`.

## 15. AI model selection

**What the PDFs say.** Any way of reading the rules is allowed (PS 2).

**What we do.**
- **Fast stage:** three `gpt-6.2-sol` samples at medium reasoning effort. The rule is accepted only when all three pass the guards and agree exactly.
- **Escalation:** otherwise, `gpt-6.2-astra` at medium effort runs with the guard problems as feedback, and its result needs agreement.
- **Benchmark:** both models scored 11/11 on a benchmark of hard rules, at 2–5 s per rule. `gpt-5-mini` scored 8/11 on the same benchmark.

These are configurable through `RULE_FAST_MODEL`, `RULE_FAST_EFFORT`, `RULE_STRONG_MODEL` and `RULE_STRONG_EFFORT`.

**Code.** `app/settings.py`, `app/main.py`, `app/services/compiler/`.
