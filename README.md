# SpeakEase AI

SpeakEase is a phone-only AI proxy for people who get anxious about calling. The caller talks only to SpeakEase. After they approve a bounded request, SpeakEase will place the outbound call to an allowlisted fictional test desk and, in a later phase, call the customer back with a verified outcome.

This repository is for the Twilio Voice AI Hackathon (Track 1: The Voice AI Agent). Five scenarios share one request lifecycle. Phase 2 adds the inbound customer leg: a signed Twilio webhook, ConversationRelay, and Claude Haiku intake. Outbound dialing, the customer callback, and the `/admin` dashboard are later phases. Approving a request enqueues a `TARGET_OUTBOUND` job and does not dial.

## Scenarios

| Scenario | Bounds |
| --- | --- |
| `FOOD_ORDER` | Fixed fictional pizza menu (Margherita, Pepperoni, Veggie Supreme; small, medium, large). Estimated total must stay within `authorized_budget`. Extras and payments are refused. |
| `SUPPORT_INQUIRY` | One approved question plus a short fictional reference id. Account changes and fees are refused. |
| `APPOINTMENT_BOOKING` | General consultation type inside an approved date/time window. Symptoms, diagnoses, history, insurance, and ID numbers are refused. |
| `RESTAURANT_RESERVATION` | Party size and an approved date/time window. Deposits are refused. |
| `ITEM_AVAILABILITY` | Item, variant, quantity, optional max price, optional same-day hold under a fictional name. Prepayment and substitutes are refused. |

Prices on the pizza menu are estimates used as a budget ceiling. Nothing in this phase places a real order, booking, or payment.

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

`COMPLETED` requires an outcome of `CONFIRMED`, `UNSUCCESSFUL`, or `UNCERTAIN`. Disconnecting before approval moves the request to `INCOMPLETE`, skips a still-pending callback, and enqueues no job. Approval moves it to `AUTHORIZED`, stores the validated payload, links the active allowlisted test target for that scenario, and enqueues one `TARGET_OUTBOUND` job. The idempotency key is `target-outbound:{request_id}`.

`scenario_type` stays null until the caller picks a scenario. `AUTHORIZED` and later statuses require one.

## Layout

```text
app/                 FastAPI app, config, models, state machine, jobs, scenarios, voice
app/voice/           Inbound webhook, ConversationRelay socket, Haiku intake
alembic/             Migration env and schema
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

Edit `.env`. Required at startup: `PUBLIC_BASE_URL`, `DATABASE_URL`, `EMERGENCY_OUTBOUND_KILL_SWITCH`, and `TEST_TARGET_PHONE` (E.164). The process exits if any of those are missing or invalid. `APP_ENV=production` additionally requires an `https` origin.

The voice webhook also needs `TWILIO_AUTH_TOKEN`. Intake needs `ANTHROPIC_API_KEY`. The process still boots without them so `/health` can pass; the webhook then returns 403 and does not open a socket.

```bash
alembic upgrade head
python -m app.seed
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

`GET /health` returns `{"status":"ok","version":"0.2.0"}`.

`python -m app.seed` upserts one active fictional test target per scenario. Run it before a live call. A later run with a different phone deactivates the previous number for that scenario. `render.yaml` runs the seed on boot after migrations.

## Inbound call

1. Twilio sends `POST /twilio/voice/inbound`.
2. The app rebuilds the public URL from `PUBLIC_BASE_URL` and checks `X-Twilio-Signature`. Behind Render, the app sees `http://` while Twilio signs `https://`. If `X-Forwarded-Proto` is `https` and `Host` matches `PUBLIC_BASE_URL`, the scheme is upgraded. A forwarded host that names a different site is ignored, and https is never downgraded.
3. A duplicate `CallSid` returns the same ConversationRelay TwiML and does not create a second request or call row.
4. The TwiML is `<Connect><ConversationRelay url="wss://.../twilio/conversation-relay">` plus `<Parameter name="callToken" value="..."/>`. The token is an HMAC bound to that CallSid, expires after `WS_TOKEN_TTL_SECONDS` (default 120), and is not put on the WebSocket URL.
5. The socket accepts a ConversationRelay `setup` message, reads `customParameters.callToken` (or a top-level `callToken` if Twilio flattens parameters), and closes with 1008 if the token is missing, expired, or for a different CallSid. A token in the query string closes the socket and is not logged.
6. The welcome greeting discloses that this is an AI research prototype and a simulated test call. Haiku (`ANTHROPIC_MODEL`, default `claude-haiku-4-5`) extracts a scenario and fields. The server validates every field with the scenario registry. The caller must say an explicit yes after the summary before the request becomes `AUTHORIZED`.
7. Speech is streamed to ConversationRelay as `text` tokens. Haiku is called with `messages.stream` and a small `max_tokens` so the HTTP side does not buffer the whole reply. The spoken summary and refusals are chosen by the server from the validated payload.
8. Silence, max duration, and a hang-up before approval mark the request `INCOMPLETE` and enqueue nothing. The daily request cap and `MAX_CONCURRENT_CALLS` reject new calls with `<Say>` and `<Hangup>`.

Caller speech is untrusted. The model cannot choose a phone number, skip approval, or override a refusal. Menu prices, budgets, time windows, PHI, and payment text are checked in the backend.

## Twilio console setup

Use the Twilio number you already have. Do not enable call recording.

1. Set `PUBLIC_BASE_URL` to the public origin Twilio calls, with no path, for example `https://speakease.onrender.com`.
2. Set `TWILIO_AUTH_TOKEN` to that account's auth token, and `TWILIO_ACCOUNT_SID` if you want the webhook to require a matching `AccountSid`.
3. In Phone Numbers, open the number, and under Voice set "A call comes in" to `Webhook`, `HTTP POST`, URL `{PUBLIC_BASE_URL}/twilio/voice/inbound`.
4. Leave the status callback empty for this phase. Outbound dialing is not implemented.
5. Confirm the account has accepted the ConversationRelay predictive/generative AI addendum. The TwiML asks for Google TTS voice `en-US-Chirp3-HD-Aoede` and Deepgram transcription. If a live call fails with Twilio error 64106, compare that voice id with the current ConversationRelay voice list before changing it.
6. Set `ANTHROPIC_API_KEY`. `ANTHROPIC_MODEL` defaults to `claude-haiku-4-5`. Confirm that model id is enabled on the key before a live call. `ANTHROPIC_MAX_TOKENS` defaults to 320 and `ANTHROPIC_TIMEOUT_SECONDS` to 8. The client does not retry, so a slow turn fails closed instead of adding dead air.

## Phase 2 live inbound smoke test

Run this before building outbound dialing. These checks were not executed in CI.

1. **Boot.** `GET /health` returns ok. `python -m app.seed` has created one active test target per scenario. `EMERGENCY_OUTBOUND_KILL_SWITCH` can stay `true`; this phase does not dial.
2. **Webhook URL.** Place a call to the Twilio number. The Voice webhook should be `POST https://<PUBLIC_BASE_URL>/twilio/voice/inbound`.
3. **Proxy and TLS.** Render terminates TLS, so the app's own request URL is `http://`. A correct `PUBLIC_BASE_URL` makes `X-Twilio-Signature` succeed. If the log says `invalid twilio signature`, the webhook URL in the Twilio console and `PUBLIC_BASE_URL` differ by scheme, host, path, or a query string. Do not point signature checks at the internal host.
4. **ConversationRelay audio.** You should hear the disclosure (AI research prototype, simulated test, no real orders or medical details) and then be able to ask for one of the five scenarios. A short reply should follow without a long silent gap. The WebSocket URL in the TwiML is `wss://<host>/twilio/conversation-relay` with no query string.
5. **Approval.** Give a bounded request, wait for the summary, and say yes. The `requests` row becomes `AUTHORIZED`, `request_payload` is the validated JSON, `target_id` points at the seeded test target, and `background_jobs` has one `PENDING` `TARGET_OUTBOUND` row. No outbound call is placed.
6. **Hang up early.** On another call, hang up before saying yes. That row becomes `INCOMPLETE`, `callback_status` is `SKIPPED`, and there is no job.
7. **Logs.** Phone numbers in the JSON logs are masked. The raw `callToken` does not appear in the logs.

Free web services sleep after about 15 minutes, and Twilio's webhook times out before a cold start finishes. Use an always-on instance before a judged demo.

## Tests

```bash
pytest
```

Tests use SQLite. Twilio signatures are produced with `twilio.request_validator.RequestValidator`. Haiku is a scripted stream. Nothing in the suite calls Twilio or Anthropic.

Job claiming on SQLite uses one atomic update so two connections cannot take the same row. PostgreSQL uses `SELECT ... FOR UPDATE SKIP LOCKED`.

Apply the migration to a fresh database with:

```bash
DATABASE_URL=postgresql+psycopg://speakease:change-me@localhost:5432/speakease alembic upgrade head
```

`postgres://` URLs from Render are rewritten to `postgresql+psycopg://`.

## Deployment

`render.yaml` defines a free web service (`numInstances: 1`) and a free Postgres 16 database in Oregon. The start command migrates, seeds fictional test targets, then runs uvicorn with `--workers 1` bound to `0.0.0.0:$PORT`. One process keeps the in-memory call session and the later in-process worker together.

Set `PUBLIC_BASE_URL` to the service's public `https` origin, `TEST_TARGET_PHONE` to a consenting fictional test number, and the Twilio and Anthropic secrets in the Render dashboard. `EMERGENCY_OUTBOUND_KILL_SWITCH` ships as `true`.

Free web services sleep after about 15 minutes idle, and free Postgres expires after 30 days. Move the web service to an always-on plan before judging.

## Environment variables

| Variable | Required to boot | Purpose |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | yes | Public http(s) origin, no path. Used to verify Twilio signatures. |
| `DATABASE_URL` | yes | PostgreSQL or SQLite URL |
| `EMERGENCY_OUTBOUND_KILL_SWITCH` | yes | `true` or `false`. Outbound dialing is not implemented yet. |
| `TEST_TARGET_PHONE` | yes | Default E.164 allowlist number |
| `TEST_TARGET_PHONE_<SCENARIO>` | no | Per-scenario override |
| `APP_ENV` | no | `local`, `test`, or `production` |
| `LOG_LEVEL` | no | `DEBUG` through `CRITICAL` |
| `TWILIO_AUTH_TOKEN` | voice | Signs webhook checks and call tokens. Webhook returns 403 if it is missing. |
| `TWILIO_ACCOUNT_SID` | no | When set, a different `AccountSid` on the webhook is rejected. |
| `TWILIO_PHONE_NUMBER` | no | E.164 Twilio number, for later phases |
| `ANTHROPIC_API_KEY` | intake | Haiku key. Turns ask the caller to repeat if it is missing. |
| `ANTHROPIC_MODEL` | no | Defaults to `claude-haiku-4-5` |
| `ANTHROPIC_MAX_TOKENS` | no | Default 320 |
| `ANTHROPIC_TIMEOUT_SECONDS` | no | Default 8 |
| `WS_TOKEN_TTL_SECONDS` | no | Default 120 |
| `INBOUND_SILENCE_SECONDS` | no | Default 15 |
| `INBOUND_SILENCE_PROMPTS` | no | Default 1 check-in, then the call ends |
| `MAX_CALL_DURATION_SECONDS` | no | Default 180 |
| `DAILY_REQUEST_CAP` | no | Default 25 |
| `MAX_CONCURRENT_CALLS` | no | Default 1 |
| `CALLBACK_MAX_ATTEMPTS` | no | Default 2. Callbacks are a later phase. |

## Not verified against a live call

- ConversationRelay audio, Google voice `en-US-Chirp3-HD-Aoede`, and Deepgram transcription were taken from Twilio's ConversationRelay TwiML reference and were not placed on a live call. Error 64106 means the voice or language is rejected by the account.
- Twilio's WebSocket messages page also says to validate `X-Twilio-Signature` on the socket handshake. This phase authenticates the `setup` event with `callToken`. The handshake header was not implemented.
- One TwiML example shows `<Parameter>` values flattened on the setup JSON. The WebSocket messages page nests them under `customParameters`. The socket accepts both.
- `claude-haiku-4-5` is the configured model id and appears in current Anthropic streaming examples. This repo did not call the live Messages API.
- `applicationReconnect` is left off. A dropped socket ends the call (Twilio 64105) instead of replaying events, which would risk a second approval. Twilio also has its own max-duration error 64104; the app enforces `MAX_CALL_DURATION_SECONDS` separately.
- Text tokens use boolean `interruptible` / `preemptible`, which is what the WebSocket message schema describes. The TwiML attribute uses `any`.

## License

MIT. See [LICENSE](LICENSE).
