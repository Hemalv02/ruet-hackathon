# Night Watch

Built by **DU_Fanta** for the RUET CSE Fest 2K27 AI Hackathon preliminary round. Night Watch is a Python 3.12 and FastAPI service that processes banking events in sequence, applies the live ruleset, and returns a synchronous JSON decision. Each `session_id` has its own balances, rules, holds, freezes, and event history.

## Run with Docker Compose

From the repository root, create the local configuration.

```sh
test -e .env || cp .env.example .env
chmod 600 .env
```

Night 0 and the supported desk phrasing compile locally without credentials. To opt into the Haiku fallback, set `ANTHROPIC_RULE_TRANSLATION_ENABLED=true` and `ANTHROPIC_API_KEY` in `.env`. Leave `DECIDE_AUTH_TOKEN` empty for the grader. With rootful Docker on Linux, if the container cannot read the bind-mounted `.env`, run `setfacl -m u:10001:r .env` to grant read access to its service UID.

```sh
docker compose config -q
docker compose up -d --build --wait
curl -fsS http://localhost:8000/health
```

The health check returns `{"status":"ok"}`. To check malformed-request handling without calling the model, send an incomplete JSON body. The response is HTTP 400 with `{"error":"MALFORMED_JSON"}`.

```sh
curl -i -sS http://localhost:8000/decide \
  -H 'Content-Type: application/json' --data-binary '{'
```

| Task | Command |
| --- | --- |
| Check service status | `docker compose ps` |
| Follow recent logs | `docker compose logs --tail=100 -f api` |
| Restart and wait for health | `docker compose restart api && docker compose up -d --wait` |
| Remove the running containers | `docker compose down` |

`docker compose down` retains the named volume. Compose mounts `.env` read-only and keeps the SQLite database, rule cache, and exchange logs under `/srv/data`. The container runs as UID/GID 10001 with a read-only root filesystem.

## Grader contract

| Request | Expected behavior |
| --- | --- |
| `GET /health` | HTTP 200 with `{"status":"ok"}` |
| `POST /decide` | Accepts one event as JSON and returns one decision or acknowledgement |
| Valid event | HTTP 200. Money events include the decision, reasons, matched rules, actions, resulting balance, and explanation. Events that reach the rule engine also include the relevant facts. |
| Invalid or unknown input | HTTP 400 with `MALFORMED_JSON`, `MISSING_FIELD`, `INVALID_FIELD`, `UNKNOWN_TYPE`, `UNKNOWN_SESSION`, or `UNKNOWN_ACCOUNT`. A rejected event leaves its sequence number available for retry. |
| Conflicting or stale sequence | HTTP 409 with `PAYLOAD_MISMATCH` or `STALE_SEQ` |
| Ruleset compilation fails | HTTP 422 with `COMPILATION_FAILED`. The event consumes its turn and replays the same error on duplicate delivery. |

Each night begins at seq 1 with `SESSION_START` and closes with `SESSION_END`. The grader allows up to 90 seconds for initial health readiness and 8 seconds for each decision. Grader nights use a 1,500 ms sequence-gap timeout and may send bursts of about 30 requests.

## How decisions flow

```mermaid
flowchart TD
    request["POST /decide"] --> admission["Validate JSON, event, and session"]
    admission -->|Reject| error["Return the contract error"]
    admission -->|Accept| sequence{"Sequence check"}
    sequence -->|Same event| replay["Replay the stored response"]
    sequence -->|Conflict or stale sequence| error
    sequence -->|New event| ordered["Process in order within the night"]
    ordered -->|Session start or rules update| compile["Compile the full ruleset or apply its failure policy"]
    ordered -->|Money event| bank["Check credit, freeze, and available funds"]
    ordered -->|Other event| other["Apply event effects and acknowledge"]
    bank -->|Evaluate rules| decide["Read facts, apply rules, hold capacity, and freeze actions"]
    bank -->|Credit or system decline| commit
    compile --> commit["Commit the event and its response"]
    decide --> commit
    other --> commit
    commit --- journal[("SQLite journal")]
    commit --> reply["Return the JSON response"]
```

Rules run in priority order with rule ID as the tie-breaker. A matched stop rule terminates evaluation. Features use the current night's processed history, including events before a rules update. Failed starts use the starting ruleset's default. Failed updates keep the previous ruleset.

SQLite restores committed balances, holds, freezes, rules, history, and replies after a restart. Run one Uvicorn worker and one replica with the database and its WAL on the same persistent volume. Set `SESSION_DB_PATH=:memory:` for local runs that should start fresh after every restart. Session isolation and duplicate replay still work within that process.

## Decisions left open by the specs

| Topic | Implementation choice |
| --- | --- |
| Several rules match | Use the strongest decision in the order `DECLINE` > `HOLD` > `APPROVE` (organizer clarification). Keep matched IDs in evaluation order. Take reasons only from matched rules whose decision equals the winning decision (organizer clarification), deduplicated in evaluation order, with `NONE` only when there are no fraud reasons. |
| What counts as the same payload | Compare normalized request fields except `received_at`, which may differ between duplicates (organizer clarification). Ignore unrelated fields and preserve the difference between an omitted memo and an explicit `null`. |
| Overlapping sequence gaps | Start waiting when the first valid event beyond a hole is admitted. Buffered events keep their original arrival times when they expose later holes. |
| Fields shared across the two PDFs | Restrict direct rule facts to applicable keywords. Ignore unlisted fields such as `LOGIN.amount` and `MFS_CASHOUT.device_id` everywhere, including history features (PS 7.2). |

See [Judgement Calls](JUDGEMENT_CALLS.md) for the rationale and the remaining grader-dependent assumptions.

## Configuration

[.env.example](.env.example) lists the available settings. The most relevant deployment and debugging options are below.

| Setting | Default | Purpose |
| --- | --- | --- |
| `ANTHROPIC_RULE_TRANSLATION_ENABLED` | `false` | Opts into Claude Haiku 5.5 for rules the local compiler and cache cannot resolve |
| `ANTHROPIC_API_KEY` | Empty | Credential for opted-in Haiku translation |
| `ANTHROPIC_SPEND_LIMIT_USD` / `ANTHROPIC_BUDGET_PATH` | `20` / `data/anthropic_budget.sqlite3` | Cumulative local Haiku spend guard and persistent ledger |
| `ANTHROPIC_REQUESTS_PER_MINUTE` / `ANTHROPIC_REQUESTS_PER_DAY` / `ANTHROPIC_TOKENS_PER_MINUTE` | `120` / `1000` / `600000` | Local request and token guards for Haiku |
| `OPENAI_RULE_TRANSLATION_ENABLED` | `false` | Opts into model translation for rules the local compiler and cache cannot resolve |
| `OPENAI_API_KEY` | Empty | Credential for opted-in model translation |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | OpenAI-compatible API base URL |
| `OPENAI_REQUESTS_PER_MINUTE` / `OPENAI_REQUESTS_PER_DAY` | `3` / `50` | Shared rolling request limits for model translation |
| `OPENAI_TOKENS_PER_MINUTE` | `10000` | Estimated token rate for model translation |
| `OPENAI_SPEND_LIMIT_USD` / `OPENAI_BUDGET_PATH` | `10` / `data/openai_budget.sqlite3` | Cumulative local spend guard and ledger path |
| `OPENAI_MAX_OUTPUT_TOKENS` | `4096` | Output cap for each model response, including reasoning |
| `RULE_FAST_MODEL` / `RULE_STRONG_MODEL` | `gpt-6.2-sol` / `gpt-6.2-astra` | First-pass and escalation models |
| `RULE_BATCH_EFFORT` | `low` | Reasoning effort for grouped first-pass calls |
| `RULE_CACHE_PATH` | `data/rule_cache.jsonl` | Cache for accepted model translations |
| `COMPILE_WAIT_SECONDS` / `RESPONSE_DEADLINE_SECONDS` | `6.0` / `7.5` | Ruleset settlement and internal request budgets |
| `DECIDE_AUTH_TOKEN` | Empty | Optional bearer token for private deployments |
| `DECIDE_MAX_BODY_BYTES` / `DECIDE_MAX_IN_FLIGHT` | 1 MiB / 160 | Request size and concurrency limits per worker |
| `SESSION_DB_PATH` | `data/sessions.sqlite3` | Session journal. Use a writable path under `/srv/data` with Compose. |
| `CAPTURE_EXCHANGES` / `EXCHANGE_CAPTURE_BODIES` | `true` / `false` | File capture is enabled for request metadata. Body capture is opt-in. |

## Run tests and replay Night 0

Use Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/) on the host.

```sh
uv sync --locked
uv run --locked pytest -q
uv run --locked python -m tests.replay_http http://localhost:8000
```

The [Night 0 fixture](tests/fixtures/night_0.json) has seven events. The HTTP replay uses a fresh session, sends the out-of-order wave, and checks the transfer's duplicate reply after the session ends. It also checks the health response and malformed JSON rejection. For a cold model-backed replay, set `RULE_CACHE_PATH` to a fresh path before starting the service.

The local spend ledger reserves money before each request at the configured models’ Standard rates and records estimated spend from returned token usage. Interrupted requests with unknown usage keep their reservation. Keep `OPENAI_BUDGET_PATH` on the persistent data volume to carry the limits across container restarts. The local ledger covers requests sent by this service. Use the provider’s hard spend cap to cover other clients on the project.

To run without Docker, use the same `.env` and start Uvicorn after `uv sync --locked`.

```sh
uv run --locked uvicorn app.main:app --no-access-log
```

## Logs and captures

Use the `X-Request-ID` response header to find a request in the structured logs. Export the current exchange metadata file while the Compose service is running.

```sh
docker compose cp api:/srv/data/exchanges.jsonl ./exchanges.jsonl
```

The exchange log rotates and retains up to three backups by default. If you enable full body capture for debugging, handle the files as private data.

## AI tooling

Codex and Claude Code were used during development. With model translation enabled, Night Watch uses the selected provider for English rules it cannot compile locally. Haiku takes precedence when both providers are configured. Haiku returns schema-constrained JSON, which the compiler converts to its condition tree and validates before activating the rule. Provider requests contain rule text and translation feedback. The service computes facts, evaluates compiled rules, and updates account state locally.
