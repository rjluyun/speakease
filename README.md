# SpeakEase AI

SpeakEase is a phone-only AI proxy for people who get anxious about calling. The caller talks only to SpeakEase. SpeakEase places the outbound call to an allowlisted fictional test desk and calls the customer back with a verified outcome.

This repository is the Phase 1 foundation for the Twilio Voice AI Hackathon (Track 1: The Voice AI Agent). It is a pluggable five-scenario phone proxy on one shared request lifecycle. Voice webhooks, ConversationRelay, outbound dialing, callbacks, and the admin dashboard are later phases.

## Phase 1 scope

- FastAPI app with fail-fast environment configuration and `GET /health`
- Structured JSON logs that mask phone numbers
- SQLAlchemy models and an Alembic migration for requests, call transactions, allowlisted targets, and background jobs
- Scenario registry with payload and outcome schemas for all five scenarios
- Deterministic request and callback state machines
- Database-backed job claiming (`FOR UPDATE SKIP LOCKED` on PostgreSQL, a single atomic `UPDATE ... RETURNING` on SQLite)
- Env-based seed of fictional test targets

## Scenarios

| Scenario | Bounds |
| --- | --- |
| `FOOD_ORDER` | Fixed fictional pizza menu (Margherita, Pepperoni, Veggie Supreme; small, medium, large). Estimated total must stay within `authorized_budget`. Extras and payments are refused. |
| `SUPPORT_INQUIRY` | One approved question plus a short fictional reference id. Account changes and fees are refused. |
| `APPOINTMENT_BOOKING` | General consultation type inside an approved date/time window. Symptoms, diagnoses, history, insurance, and ID numbers are refused. |
| `RESTAURANT_RESERVATION` | Party size and an approved date/time window. Deposits are refused. |
| `ITEM_AVAILABILITY` | Item, variant, quantity, optional max price, optional same-day hold under a fictional name. Prepayment and substitutes are refused. |

Prices on the pizza menu are estimates used as a budget ceiling.

## Request lifecycle

`request_status` is the only request lifecycle. `outcome` and `callback_status` are separate columns.

```mermaid
stateDiagram-v2
    [*] --> IN_PROGRESS
    IN_PROGRESS --> INCOMPLETE
    IN_PROGRESS --> AUTHORIZED
    AUTHORIZED --> CALLING_TARGET
    CALLING_TARGET --> COMPLETED
    INCOMPLETE --> [*]
    COMPLETED --> [*]
```

`COMPLETED` requires an outcome of `CONFIRMED`, `UNSUCCESSFUL`, or `UNCERTAIN`. Any other transition is rejected. Disconnecting before approval moves the request to `INCOMPLETE` and skips a still-pending callback.

## Layout

```text
app/                 FastAPI app, config, models, state machine, jobs, scenarios
alembic/             Migration env and initial schema
tests/               pytest suite
render.yaml          Single-instance web service and Postgres
```

## Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`. Required values are `PUBLIC_BASE_URL`, `DATABASE_URL`, `EMERGENCY_OUTBOUND_KILL_SWITCH`, and `TEST_TARGET_PHONE` (E.164). The process exits on startup if any of those are missing or invalid. `APP_ENV=production` additionally requires an `https` origin.

```bash
alembic upgrade head
python -m app.seed
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

`GET /health` returns `{"status":"ok","version":"0.1.0"}`.

`python -m app.seed` upserts one active fictional test target per scenario. A later run with a different phone deactivates the previous number for that scenario so the allowlist matches the environment.

## Tests

```bash
pytest
```

Tests use SQLite. Job claiming on SQLite uses one atomic update so two connections cannot take the same row. PostgreSQL uses `SELECT ... FOR UPDATE SKIP LOCKED`.

Apply the migration to a fresh database with:

```bash
DATABASE_URL=postgresql+psycopg://speakease:change-me@localhost:5432/speakease alembic upgrade head
```

`postgres://` URLs from Render are rewritten to `postgresql+psycopg://`.

## Deployment

`render.yaml` defines a free web service (`numInstances: 1`) and a free Postgres 16 database in Oregon. The start command runs migrations, then uvicorn with `--workers 1` bound to `0.0.0.0:$PORT`.

Set `PUBLIC_BASE_URL` to the service's public `https` origin and `TEST_TARGET_PHONE` to a consenting fictional test number before the service can boot. `EMERGENCY_OUTBOUND_KILL_SWITCH` ships as `true`.

Free web services sleep after about 15 minutes idle, and free Postgres expires after 30 days. Move the web service to an always-on plan before judging.

## Environment variables

| Variable | Required in Phase 1 | Purpose |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | yes | Public http(s) origin, no path |
| `DATABASE_URL` | yes | PostgreSQL or SQLite URL |
| `EMERGENCY_OUTBOUND_KILL_SWITCH` | yes | `true` or `false` |
| `TEST_TARGET_PHONE` | yes | Default E.164 allowlist number |
| `TEST_TARGET_PHONE_<SCENARIO>` | no | Per-scenario override |
| `APP_ENV` | no | `local`, `test`, or `production` |
| `LOG_LEVEL` | no | `DEBUG` through `CRITICAL` |
| `TWILIO_*`, `ANTHROPIC_API_KEY` | no | Used in later phases |
| `ANTHROPIC_MODEL` | no | Defaults to `claude-haiku-4-5`; confirm the id before Phase 2 |
| `MAX_CALL_DURATION_SECONDS` | no | Default 180 |
| `DAILY_REQUEST_CAP` | no | Default 25 |
| `MAX_CONCURRENT_CALLS` | no | Default 1 |
| `CALLBACK_MAX_ATTEMPTS` | no | Default 2 |

## License

MIT. See [LICENSE](LICENSE).
