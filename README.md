# Night Watch

Night Watch is a stateful fraud-rule service for the RUET CSE Fest preliminary round. `GET /health` returns HTTP 200 with `{"status":"ok"}`. `POST /decide` accepts one event and returns its decision or acknowledgement synchronously.

## Run locally

Use Python 3.12 and [uv](https://docs.astral.sh/uv/getting-started/installation/) on macOS or Linux.

```sh
cp -n .env.example .env
chmod 600 .env
# Set OPENAI_API_KEY in .env to translate live English rules.
uv sync --locked
uv run --locked uvicorn app.main:app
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

For judging, put the service behind public HTTPS and run one Uvicorn worker and one replica. The worker holds active sessions and duplicate responses in memory. A restart loses active sessions. Keep the worker running for the evaluation window, and run the HTTP replay against the public base URL before submission. To verify cold rule translation locally, point `RULE_CACHE_PATH` at a fresh file before starting the service.

## Configuration

`app/settings.py` validates `.env` on startup and rejects any undeclared key. Environment overrides take precedence for declared fields.

| Setting | Default | Purpose |
| --- | --- | --- |
| `LOG_LEVEL` | `INFO` | Level for structured logs on stdout |
| `CAPTURE_EXCHANGES` | `true` | Record HTTP bodies to JSONL |
| `EXCHANGE_LOG_PATH` | `data/exchanges.jsonl` | Capture destination. Use a path under `data/` with Compose. |
| `OPENAI_API_KEY` | empty | Grants access to the rule translation provider |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | SDK base URL |
| `OPENAI_TIMEOUT_SECONDS` | `30` | SDK request timeout in seconds |
| `RULE_FAST_MODEL` | `gpt-6.2-sol` | First model used for English rules |
| `RULE_STRONG_MODEL` | `gpt-6.2-astra` | Escalation model |
| `RULE_CACHE_PATH` | `data/rule_cache.jsonl` | Cache of accepted compiled rules |
| `COMPILE_WAIT_SECONDS` | `6.0` | Checkpoint for a validated draft while compilation continues |
| `RESPONSE_DEADLINE_SECONDS` | `7.5` | Internal deadline before the grader's eight-second cutoff |

## Run the tests

```sh
uv run --locked pytest -q
uv run --locked python -m tests.replay_http https://your-service.example
```

The unit suite uses deterministic model responses. The HTTP replay sends all seven Night 0 events, including the out-of-order wave, then checks an exact replay of the transfer after `SESSION_END`. It uses a fresh session ID on each run.

## Review evaluation traffic

Each request gets an `X-Request-ID` response header. The same ID appears in the stdout access log and JSONL record. Healthy `/health` requests appear in JSONL and at debug level on stdout.

Each JSONL line holds the HTTP method, path, query, status, timing, and request and response bodies, including validation errors and other HTTP error responses. A body's `body_encoding` is `utf-8` or `base64`. For JSON payloads, parse the decoded body as JSON to turn it back into data. Interrupted exchanges include completion flags. Capture buffers bodies in memory and is intended for finite API payloads.

Local capture is at `data/exchanges.jsonl`. Compose persists capture across container restarts in a named volume. Export it while the service is running.

```sh
docker compose cp api:/srv/data/exchanges.jsonl ./exchanges.jsonl
```

Treat captures as private. Full payloads and query strings can contain secrets or personal data. Git and Docker builds exclude the capture files. Keep the JSONL for the judging window or disable capture with `CAPTURE_EXCHANGES=false`.
