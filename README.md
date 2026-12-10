# Night Watch

Night Watch is a stateful fraud-rule service for the RUET CSE Fest preliminary round. `GET /health` returns HTTP 200 with `{"status":"ok"}`. `POST /decide` accepts one event and returns its decision or acknowledgement synchronously.

## Run locally

Use Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/) on macOS or Linux.

```sh
cp -n .env.example .env
chmod 600 .env
# Set OPENAI_API_KEY in .env to translate live English rules.
uv sync --locked
uv run --locked uvicorn app.main:app --no-access-log
```

```sh
curl -fsS http://localhost:8000/health
uv run --locked python -m tests.replay_http http://localhost:8000
```

## Run in Docker

```sh
cp -n .env.example .env
chmod 600 .env
docker compose up --build --wait
curl -fsS http://localhost:8000/health
docker compose logs -f api
```

Compose exposes port 8000 on the host. The service runs as UID and GID 10001 with a read-only root filesystem, all Linux capabilities dropped, and privilege escalation blocked. Compose mounts `.env` read-only. On native Linux, keep the file private and grant the container user read access with `setfacl -m u:10001:r .env` if needed.

For judging, put the service behind public HTTPS and run one Uvicorn worker and one replica. The SQLite journal restores committed balances, history, active rules, and duplicate responses after restart. Mount persistent storage for `SESSION_DB_PATH`. Compose already backs `/srv/data` with a named volume. The service needs its SQLite database and WAL on the same volume. Pending requests that had no committed response can be delivered again after restart.

Every new `session_id` starts with exactly the accounts and rules in its `SESSION_START`. Use `SESSION_DB_PATH=:memory:` to keep the same per-night behavior without writing a session database to disk. This mode starts with no sessions after a restart.

Keep the service up for the evaluation window and run the HTTP replay against the public base URL before submission. To verify cold rule translation, point `RULE_CACHE_PATH` at a fresh file before starting the service.

The compiler resolves supported single-condition rules locally, including explicit merchant, memo, and amount comparisons and clearly described history windows. Other rule text uses the configured model provider. The fast stage can group three to five uncached rules into one call per sample and validates each returned rule against its own text.

## Configuration

`app/settings.py` validates `.env` on startup and rejects any undeclared key. Environment overrides take precedence for declared fields.

| Setting | Default | Purpose |
| --- | --- | --- |
| `LOG_LEVEL` | `INFO` | Level for structured logs on stdout |
| `CAPTURE_EXCHANGES` | `true` | Record HTTP metadata to JSONL |
| `EXCHANGE_CAPTURE_BODIES` | `false` | Include bounded `POST /decide` bodies in JSONL |
| `EXCHANGE_LOG_PATH` | `data/exchanges.jsonl` | Capture destination. Use a path under `data/` with Compose. |
| `EXCHANGE_LOG_MAX_BYTES` | `10485760` | Size limit for each exchange log file in bytes |
| `EXCHANGE_LOG_BACKUPS` | `3` | Number of rotated exchange log files to keep |
| `DECIDE_AUTH_TOKEN` | empty | Optional shared bearer token for private clients. Leave empty for the contest grader. |
| `DECIDE_MAX_BODY_BYTES` | `1048576` | Maximum request size for `POST /decide` |
| `DECIDE_BODY_TIMEOUT_SECONDS` | `2.0` | Time limit for reading a `POST /decide` body |
| `DECIDE_MAX_IN_FLIGHT` | `160` | Simultaneous `POST /decide` requests allowed per worker |
| `OPENAI_API_KEY` | empty | Grants access to the rule translation provider |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | SDK base URL |
| `OPENAI_TIMEOUT_SECONDS` | `30` | SDK request timeout in seconds |
| `RULE_FAST_MODEL` | `gpt-6.2-sol` | First model used for English rules |
| `RULE_BATCH_EFFORT` | `low` | Reasoning effort for grouped first-pass calls |
| `RULE_STRONG_MODEL` | `gpt-6.2-astra` | Escalation model |
| `RULE_DEADLINE_SECONDS` | `6.0` | Maximum time a distinct rule may occupy compiler capacity |
| `RULE_MAX_PENDING` | `64` | Maximum distinct rule texts queued or translating per worker |
| `RULE_CACHE_PATH` | `data/rule_cache.jsonl` | Cache of accepted compiled rules |
| `COMPILE_WAIT_SECONDS` | `6.0` | Ruleset compilation budget from request arrival. Expiration returns `422 COMPILATION_FAILED`. |
| `RESPONSE_DEADLINE_SECONDS` | `7.5` | Internal deadline before the grader's eight-second cutoff |
| `SESSION_DB_PATH` | `data/sessions.sqlite3` | Durable session journal on a writable volume, or `:memory:` for a disposable session store |
| `SESSION_DB_MAX_BYTES` | `536870912` | SQLite main database size limit. Leave additional disk space for the WAL. |
| `SESSION_ACTIVE_IDLE_SECONDS` | `259200` | Expire inactive, unfinished nights after 72 hours |
| `SESSION_COMPLETED_RETENTION_SECONDS` | `172800` | Retain completed nights for duplicate replay for up to 48 hours |
| `SESSION_MAX_ACTIVE` | `1024` | Maximum active nights |
| `SESSION_MAX_COMPLETED` | `4096` | Maximum completed nights retained, with oldest evicted first |
| `SESSION_MAX_EVENTS` | `25000` | Event admission cap per night. `SESSION_END` can still close a capped night. |

## Run the tests

```sh
uv run --locked pytest -q
uv run --locked python -m tests.replay_http https://your-service.example
```

The unit suite uses deterministic model responses. The HTTP replay sends all seven Night 0 events, including the out-of-order wave, then checks an exact replay of the transfer after `SESSION_END`. It uses a fresh session ID on each run.

## Review evaluation traffic

Each request gets an `X-Request-ID` response header. The same ID appears in the stdout access log and JSONL record. Healthy `/health` requests appear in JSONL and at debug level on stdout.

Each JSONL line records the method, route, status, timing, body sizes and completion flags. Set `EXCHANGE_CAPTURE_BODIES=true` to include the bounded request and response bodies for `POST /decide`. A recorded body's `body_encoding` is `utf-8` or `base64`. Query strings and authorization headers are excluded.

Local capture is at `data/exchanges.jsonl`. Older records rotate into numbered files. A bounded write queue keeps capture I/O outside request processing and drops capture entries if the disk falls behind. Compose persists capture in a named volume. Export the files while the service is running.

```sh
docker compose cp api:/srv/data/exchanges.jsonl ./exchanges.jsonl
```

Treat captures as private. Full payloads can contain secrets or personal data. Git and Docker builds exclude the capture files. Set `CAPTURE_EXCHANGES=false` to turn off file capture.
