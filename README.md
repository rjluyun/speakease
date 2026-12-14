# SpeakEase AI

SpeakEase is a phone-only AI proxy for people who get anxious about calling. The caller talks only to SpeakEase. After they approve a bounded request, an in-process worker places one outbound call to an allowlisted fictional test desk, then calls the customer back with a deterministic spoken summary of the verified outcome. `/admin` is a read-only operator view of those requests.

This repository is for the Twilio Voice AI Hackathon (Track 1: The Voice AI Agent). Five scenarios share one request lifecycle. Phase 2 is the inbound customer leg. Phase 3 claims the `TARGET_OUTBOUND` job and dials only an allowlisted test target, then runs ConversationRelay with Claude Haiku. The backend, not the model, decides `CONFIRMED`, `UNSUCCESSFUL`, or `UNCERTAIN`. Phase 4 speaks that stored outcome back to the caller's own number with Twilio `<Say>`. The callback does not call a language model.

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

When that target call stores an outcome, the same transaction enqueues one `CUSTOMER_CALLBACK` job. The idempotency key is `customer-callback:{request_id}`. A repeated status callback does not insert a second job. `callback_status` then moves on its own: `PENDING` → `IN_PROGRESS` → `SENT`, `FAILED`, or `SKIPPED`. It does not change `request_status` or `outcome`.

`scenario_type` stays null until the caller picks a scenario. `AUTHORIZED` and later statuses require one.

## Layout

```text
app/                 FastAPI app, config, models, state machine, jobs, scenarios, voice
app/admin/           Read-only /admin login, session, and queries
app/templates/admin/ Server-rendered dashboard pages
app/voice/           Inbound webhook, ConversationRelay socket, Haiku intake, callback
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

`GET /health` returns `{"status":"ok","version":"0.6.0"}`.

`python -m app.seed` upserts one active fictional test target per scenario. Run it before a live call. A later run with a different phone deactivates the previous number for that scenario. `render.yaml` runs the seed on boot after migrations.

## Admin dashboard

`/admin` lists requests, counts, and the inbound, outbound, and callback legs. It does not place calls or change rows. There is no JSON API for the same data.

`GET /admin/login` renders the form. `POST /admin/login` and `POST /admin/logout` require the CSRF token from that form. The session cookie is signed, `HttpOnly`, and `SameSite=Lax`, with `Path=/admin`. It is `Secure` when `PUBLIC_BASE_URL` is `https` or `APP_ENV=production`. `ADMIN_SESSION_TTL_SECONDS` is the lifetime (default 28800).

The password is checked against `ADMIN_PASSWORD_HASH` (PBKDF2-HMAC-SHA256). `ADMIN_SESSION_SECRET` signs the cookie. If either is unset or blank, login is denied. Failed attempts are counted per client address. `TRUSTED_PROXY_HOPS` defaults to 0, which ignores `X-Forwarded-For` and uses the socket address. Set it to the number of proxies you trust (Render's blueprint uses 1). The limiter then takes that many hops from the right of `X-Forwarded-For`. A short or unparsable header falls back to the socket address, so a spoofed left-hand entry does not open a new window. The failure that reaches `ADMIN_LOGIN_MAX_FAILURES` (default 5) inside `ADMIN_LOGIN_WINDOW_SECONDS` (default 900), and every later attempt in that window, returns HTTP 429.

Phone numbers on the page use the same masking helper as the logs. Transcripts, call SIDs, tokens, and the password hash are not rendered.

```bash
python -m app.admin.passwords
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Filters are query parameters on `GET /admin`: `from_date`, `to_date`, `request_id`, `scenario_type`, `status` (`request_status`), and `outcome`. Dates are inclusive UTC calendar days.

## Inbound call

1. Twilio sends `POST /twilio/voice/inbound`.
2. The app rebuilds the public URL from `PUBLIC_BASE_URL` and checks `X-Twilio-Signature`. Behind Render, the app sees `http://` while Twilio signs `https://`. If `X-Forwarded-Proto` is `https` and `Host` matches `PUBLIC_BASE_URL`, the scheme is upgraded. A forwarded host that names a different site is ignored, and https is never downgraded.
3. A duplicate `CallSid` returns the same ConversationRelay TwiML and does not create a second request or call row.
4. The TwiML is `<Connect><ConversationRelay url="wss://.../twilio/conversation-relay">` plus `<Parameter name="callToken" value="..."/>`. The token is an HMAC bound to that CallSid, expires after `WS_TOKEN_TTL_SECONDS` (default 120), and is not put on the WebSocket URL.
5. The socket accepts a ConversationRelay `setup` message, reads `customParameters.callToken` (or a top-level `callToken` if Twilio flattens parameters), and closes with 1008 if the token is missing, expired, replayed, for a different CallSid, or for the other leg. The first successful setup stores the nonce on the call row, so a restart does not make that token usable again. A token in the query string closes the socket and is not logged. Inbound duration is enforced in the socket from `MAX_CALL_DURATION_SECONDS`. Outbound and callback legs also pass that value as Twilio `time_limit`.
6. The welcome greeting discloses that this is an AI research prototype and a simulated test call. Haiku (`ANTHROPIC_MODEL`, default `claude-haiku-4-5`) extracts a scenario and fields. The server validates every field with the scenario registry. The caller must say an explicit yes after the summary before the request becomes `AUTHORIZED`.
7. Speech is streamed to ConversationRelay as `text` tokens. Haiku is called with `messages.stream` and a small `max_tokens` so the HTTP side does not buffer the whole reply. The spoken summary and refusals are chosen by the server from the validated payload.
8. Silence, max duration, and a hang-up before approval mark the request `INCOMPLETE` and enqueue nothing. The daily request cap and `MAX_CONCURRENT_CALLS` reject new calls with `<Say>` and `<Hangup>`.

Caller speech is untrusted. The model cannot choose a phone number, skip approval, or override a refusal. Menu prices, budgets, time windows, PHI, and payment text are checked in the backend.

## Twilio console setup

Use the Twilio number you already have. Do not enable call recording.

1. Set `PUBLIC_BASE_URL` to the public origin Twilio calls, with no path, for example `https://speakease.onrender.com`.
2. Set `TWILIO_AUTH_TOKEN` to that account's auth token, and `TWILIO_ACCOUNT_SID` if you want the webhook to require a matching `AccountSid`.
3. In Phone Numbers, open the number, and under Voice set "A call comes in" to `Webhook`, `HTTP POST`, URL `{PUBLIC_BASE_URL}/twilio/voice/inbound`.
4. Leave the inbound status callback empty. Outbound calls set their own status callback to `{PUBLIC_BASE_URL}/twilio/voice/outbound/status`. Customer callbacks set `{PUBLIC_BASE_URL}/twilio/voice/callback/status`. Do not point the Twilio number's voice webhook at the callback URL.
5. Confirm the account has accepted the ConversationRelay predictive/generative AI addendum. The TwiML asks for Google TTS voice `en-US-Chirp3-HD-Aoede` and Deepgram transcription. If a live call fails with Twilio error 64106, compare that voice id with the current ConversationRelay voice list before changing it.
6. Set `ANTHROPIC_API_KEY`. `ANTHROPIC_MODEL` defaults to `claude-haiku-4-5`. Confirm that model id is enabled on the key before a live call. `ANTHROPIC_MAX_TOKENS` defaults to 320 and `ANTHROPIC_TIMEOUT_SECONDS` to 8. The client does not retry, so a slow turn fails closed instead of adding dead air.

## Phase 2 live inbound smoke test

Run this before building outbound dialing. These checks were not executed in CI.

1. **Boot.** `GET /health` returns ok. `python -m app.seed` has created one active test target per scenario. With `EMERGENCY_OUTBOUND_KILL_SWITCH=true` the worker keeps running and does not dial. Set it to `false` only when the allowlisted test number should actually be called.
2. **Webhook URL.** Place a call to the Twilio number. The Voice webhook should be `POST https://<PUBLIC_BASE_URL>/twilio/voice/inbound`.
3. **Proxy and TLS.** Render terminates TLS, so the app's own request URL is `http://`. A correct `PUBLIC_BASE_URL` makes `X-Twilio-Signature` succeed. If the log says `invalid twilio signature`, the webhook URL in the Twilio console and `PUBLIC_BASE_URL` differ by scheme, host, path, or a query string. Do not point signature checks at the internal host.
4. **ConversationRelay audio.** You should hear the disclosure (AI research prototype, simulated test, no real orders or medical details) and then be able to ask for one of the five scenarios. A short reply should follow without a long silent gap. The WebSocket URL in the TwiML is `wss://<host>/twilio/conversation-relay` with no query string.
5. **Approval.** Give a bounded request, wait for the summary, and say yes. With `EMERGENCY_OUTBOUND_KILL_SWITCH` off, the `requests` row becomes `AUTHORIZED`, `request_payload` is the validated JSON, `target_id` points at the seeded test target, and `background_jobs` has one `PENDING` `TARGET_OUTBOUND` row. The worker then dials that target. If the switch is on, the caller hears that the line is paused, the request stays `IN_PROGRESS`, and no job is enqueued. A request that was already authorized before the switch was turned on keeps its pending job, and the worker does not dial it until the switch is off.
6. **Hang up early.** On another call, hang up before saying yes. That row becomes `INCOMPLETE`, `callback_status` is `SKIPPED`, and there is no job.
7. **Logs.** Phone numbers in the JSON logs are masked. The raw `callToken` does not appear in the logs.

Free web services sleep after about 15 minutes, and Twilio's webhook times out before a cold start finishes. Use an always-on instance before a judged demo.

## Outbound target call

The FastAPI lifespan starts one asyncio worker when `OUTBOUND_WORKER_ENABLED` is true (the default). Each poll, at `OUTBOUND_POLL_SECONDS`:

1. If `EMERGENCY_OUTBOUND_KILL_SWITCH` is true, or `TWILIO_PHONE_NUMBER` is unset, the worker does not claim a job. The same switch also refuses a new inbound authorization.
2. It skips the claim while an open call would exceed `MAX_CONCURRENT_CALLS`, or today's outbound calls would exceed `DAILY_REQUEST_CAP`.
3. It claims the oldest due `TARGET_OUTBOUND` job (`FOR UPDATE SKIP LOCKED` on Postgres, one atomic update on SQLite), then the oldest due `CUSTOMER_CALLBACK` job. A callback job is not claimed by the target query.
4. The request's `target_id` must be a row in `targets` with `is_test_target` and `is_active`, and `target_type` must match `scenario_type`. Anything else completes the request as `UNSUCCESSFUL` and does not dial.
5. Before Twilio is called, the worker commits a `call_transactions` row with a placeholder sid (`PD` plus a random token) and moves the request to `CALLING_TARGET`. The TwiML URL is `{PUBLIC_BASE_URL}/twilio/voice/outbound?attempt=<token>`. The status callback is `{PUBLIC_BASE_URL}/twilio/voice/outbound/status?attempt=<token>`. `time_limit` is `MAX_CALL_DURATION_SECONDS`. Logs mask the number. After Twilio returns a CallSid, the placeholder is replaced. A client error that means the call was not accepted deletes the placeholder and completes the request as `UNSUCCESSFUL` without dialing again.

When the target answers, the TwiML webhook checks `X-Twilio-Signature` the same way the inbound webhook does. `AnsweredBy` starting with `machine` (or `fax`) hangs up and records `UNSUCCESSFUL`. A human answer returns ConversationRelay pointed at `wss://<host>/twilio/conversation-relay/outbound` with `<Parameter name="callToken">`. That token is bound to the outbound CallSid and is not valid on the inbound socket.

The opening line discloses an automated AI and a simulated test, then states the approved request from the scenario registry. Follow-up answers are built only from `request_payload`. The model extracts fields; the server decides:

- `CONFIRMED` only when the target explicitly confirms and the registry accepts the total, slot, party size, stock, or ticket inside the approved bounds.
- `UNSUCCESSFUL` when the target rejects, is unavailable, or the offer breaks a bound (budget, window, substitution, fee, PHI, account change). Busy, no-answer, failed, and canceled status callbacks are `UNSUCCESSFUL` too.
- `UNCERTAIN` when acceptance cannot be verified, including an unclear end after one clarification and a disconnect after a possible yes. The worker does not enqueue another dial.

A repeated status callback does not change the outcome. It does ensure the single `CUSTOMER_CALLBACK` job exists. A target job left `IN_PROGRESS` with no call row after a restart is closed as `UNCERTAIN` instead of being dialed again. A placeholder sid is reconciled when a signed status or TwiML webhook includes the same `attempt` token, or when startup recovery can list recent Twilio calls and find that token on the call URL. If neither finds a CallSid, the attempt is closed as `UNCERTAIN` and is not dialed again. A later webhook can still attach the CallSid without changing that outcome. The uncertain outcome still gets one callback job, and the callback says the result could not be verified.

## Customer callback

After the outcome commit, the same worker claims `CUSTOMER_CALLBACK` jobs. On each poll it still claims a target job first.

1. `EMERGENCY_OUTBOUND_KILL_SWITCH`, a missing `TWILIO_PHONE_NUMBER`, `MAX_CONCURRENT_CALLS`, and `DAILY_REQUEST_CAP` are checked before the job is claimed. The daily cap counts callback call rows created today. The concurrency cap counts every open call.
2. The dialed number is `requests.customer_phone` and nothing else. A missing, non-E.164, or withheld caller id (`anonymous`, `restricted`, `unknown`, `unavailable`, or the legacy keypad spellings such as `+266696687`) sets `callback_status` to `SKIPPED`, completes the job, and does not call Twilio. Logs show the masked number.
3. The worker commits a placeholder callback row before dialing. Twilio Calls is created with `machine_detection` from `CALLBACK_MACHINE_DETECTION` (`DetectMessageEnd` by default, or `Enable`), `record` false, and `time_limit` of `MAX_CALL_DURATION_SECONDS`. The TwiML URL is `{PUBLIC_BASE_URL}/twilio/voice/callback?attempt=<token>`. The status callback is `{PUBLIC_BASE_URL}/twilio/voice/callback/status?attempt=<token>`. A rejected dial deletes the placeholder and follows the retry schedule. A crash after accept is reconciled the same way as the target leg.
4. Both webhooks check `X-Twilio-Signature` with the same `PUBLIC_BASE_URL` / `X-Forwarded-Proto` reconstruction as the other voice webhooks.
5. The spoken text comes from the scenario registry's callback summary and the stored outcome only. `CONFIRMED` includes the verified total and ETA, answer or reference number, slot, or stock, price, and hold. `UNSUCCESSFUL` includes the stored reason and, when `outcome_details` has `alternative`, says that alternative was not booked. `UNCERTAIN` says the outcome could not be verified. The TwiML is `<Pause>`, `<Say>`, `<Pause>`, `<Say>`. There is no ConversationRelay session and no model call on this leg.
6. `DetectMessageEnd` waits for the voicemail beep before Twilio requests that TwiML, so the script is left on the machine. `AnsweredBy` of `fax` hangs up and counts as a failed attempt. A human, `unknown`, or `machine_end_*` result plays the script.
7. Busy, no-answer, failed, and canceled callbacks schedule another attempt until `CALLBACK_MAX_ATTEMPTS`. The wait is `CALLBACK_BACKOFF_SECONDS * 2^(attempt-1)`. The job returns to `PENDING` with that `scheduled_at`, and `callback_status` is `FAILED` until the next attempt moves it back to `IN_PROGRESS`. After the last attempt, `callback_status` stays `FAILED` and the job is `FAILED`. A duplicate status callback does not schedule a second retry.
8. A completed call whose TwiML was the spoken script sets `callback_status` to `SENT`. The request outcome is not edited.

On startup the FastAPI lifespan runs recovery before the worker loop. The worker runs it again. Recovery does not dial. A callback job left `IN_PROGRESS` with no call row is marked `FAILED` and is not dialed again. A placeholder row is attached to the real CallSid when the `attempt` token matches a webhook or a Twilio call listing. If it does not match, the job is marked `FAILED` and is not dialed again, because Twilio may already have accepted the call. A stored CallSid that is still open is left for the status webhook. A finished request that has no callback job yet gets the one idempotent job.

When `DATA_RETENTION_DAYS` is greater than 0, startup and the worker delete `COMPLETED` and `INCOMPLETE` requests older than that many days, including their call rows and jobs. `0` keeps every row. In-flight requests and allowlisted targets are not deleted. Running the sweep again deletes nothing new.

## Manual live-test checklist

Use fictional 555 numbers in config. The examples below are not real subscribers. Do not enable call recording. Set `EMERGENCY_OUTBOUND_KILL_SWITCH=false` only while a consenting person is at `TEST_TARGET_PHONE`. Keep `CALLBACK_MAX_ATTEMPTS` at 2 for the first pass.

Suggested numbers:

| Role | Value |
| --- | --- |
| SpeakEase Twilio number | Your Twilio number, set as `TWILIO_PHONE_NUMBER` |
| Food-order test desk | `TEST_TARGET_PHONE=+15555550100` (or your consenting test handset) |
| Customer | The phone you call from. It must send E.164 caller ID. Withheld caller ID is skipped. |

### Food order

1. Call the Twilio number. You should hear the AI research prototype disclosure.
2. Say you want one large pepperoni for Ada Lovelace with a budget of 30 dollars. The summary should mention Pepperoni and the estimated total of 18.50 dollars. Say "Yes, I approve."
3. SpeakEase hangs up. The worker calls only the allowlisted test desk, discloses a simulated test, and asks for a total at or under the budget and an ETA.
4. On the test desk, say the total is 18 dollars and the ETA is 25 minutes, and that it is confirmed. Do not offer a substitute.
5. Your phone should ring. The callback is not a conversation. You should hear a short pause, then a statement that the order was confirmed, the verified total is 18.00 dollars, and the ETA is 25 minutes, then a pause and the same sentence again.

### Appointment

1. Call again. Ask for a general checkup for Ada Lovelace between 15 June 2026 14:00 UTC and 18:00 UTC. Say "Yes, I approve" after the summary. Do not give symptoms, insurance, or an ID number. SpeakEase should refuse those if you try.
2. On the test desk, confirm a slot at 15:00 UTC inside that window and no booking fee.
3. The callback should say the appointment was confirmed for a general checkup at 2026-06-15 15:00 UTC, then repeat once. It should not say a diagnosis or a fee.

### What to check in the database

For the request id in the logs (the phone digits in the logs are masked):

- `requests.request_status` is `COMPLETED` and stays that way after the callback.
- `requests.outcome` is `CONFIRMED`, `UNSUCCESSFUL`, or `UNCERTAIN` and matches what was said. An uncertain callback says the outcome could not be verified and does not claim the request was accepted.
- `requests.callback_status` is `SENT` after the callback completes, `SKIPPED` if the caller id was withheld, or `FAILED` after the last unanswered attempt.
- `call_transactions` has three rows for that request: `CUSTOMER_INBOUND`, `TARGET_OUTBOUND`, and `CUSTOMER_CALLBACK`. The callback row's `To` side is the customer number, not the test desk.
- `background_jobs` has one `TARGET_OUTBOUND` row and one `CUSTOMER_CALLBACK` row. The callback idempotency key is `customer-callback:{request_id}`.

### What to check in the logs

- Search for `customer callback dialed`. The `to=` value is masked (for `+15555550123`, expect a form like `+155****0123`). The raw E.164 value should not appear.
- A withheld caller logs `customer callback skipped` and does not log a Twilio call create.
- `invalid twilio signature` means `PUBLIC_BASE_URL` does not match the webhook URL Twilio signed.

Repeat one order and hang the test desk up without a clear yes. The callback should say the outcome could not be verified. `outcome` stays `UNCERTAIN`, and there is still only one target call.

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

`render.yaml` defines a free web service (`numInstances: 1`) and a free Postgres 16 database in Oregon. The start command migrates, seeds fictional test targets, then runs uvicorn with `--workers 1` bound to `0.0.0.0:$PORT`. That single process runs the WebSocket sessions and the outbound job loop together.

Set `PUBLIC_BASE_URL` to the service's public `https` origin, `TEST_TARGET_PHONE` to a consenting fictional test number, and the Twilio and Anthropic secrets in the Render dashboard. `EMERGENCY_OUTBOUND_KILL_SWITCH` ships as `true`. Set `ADMIN_PASSWORD_HASH` and `ADMIN_SESSION_SECRET` before using `/admin`. Until both are set, login is denied.

Free web services sleep after about 15 minutes idle, and free Postgres expires after 30 days. Move the web service to an always-on plan before judging.

## Environment variables

| Variable | Required to boot | Purpose |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | yes | Public http(s) origin, no path. Used to verify Twilio signatures. |
| `DATABASE_URL` | yes | PostgreSQL or SQLite URL |
| `EMERGENCY_OUTBOUND_KILL_SWITCH` | yes | `true` refuses new authorizations and stops the worker from dialing targets or callbacks. Jobs that were already pending stay pending. |
| `TEST_TARGET_PHONE` | yes | Default E.164 allowlist number |
| `TEST_TARGET_PHONE_<SCENARIO>` | no | Per-scenario override |
| `APP_ENV` | no | `local`, `test`, or `production` |
| `LOG_LEVEL` | no | `DEBUG` through `CRITICAL` |
| `TWILIO_AUTH_TOKEN` | voice | Signs webhook checks and call tokens. Webhook returns 403 if it is missing. |
| `TWILIO_ACCOUNT_SID` | no | When set, a different `AccountSid` on the webhook is rejected. |
| `TWILIO_PHONE_NUMBER` | outbound | E.164 caller ID. The worker does not dial until this is set. |
| `ANTHROPIC_API_KEY` | intake | Haiku key. Turns ask the caller to repeat if it is missing. |
| `ANTHROPIC_MODEL` | no | Defaults to `claude-haiku-4-5` |
| `ANTHROPIC_MAX_TOKENS` | no | Default 320 |
| `ANTHROPIC_TIMEOUT_SECONDS` | no | Default 8 |
| `WS_TOKEN_TTL_SECONDS` | no | Default 120 |
| `INBOUND_SILENCE_SECONDS` | no | Default 15. Also used on the outbound leg. |
| `INBOUND_SILENCE_PROMPTS` | no | Default 1 check-in, then the call ends |
| `OUTBOUND_POLL_SECONDS` | no | Default 2. How often the worker looks for a due job. |
| `OUTBOUND_RING_TIMEOUT_SECONDS` | no | Default 20. Twilio ring timeout before no-answer. |
| `OUTBOUND_WORKER_ENABLED` | no | Default true. `false` leaves jobs pending. |
| `MAX_CALL_DURATION_SECONDS` | no | Default 180 |
| `DAILY_REQUEST_CAP` | no | Default 25 |
| `MAX_CONCURRENT_CALLS` | no | Default 1 |
| `CALLBACK_MAX_ATTEMPTS` | no | Default 2. Unanswered callbacks stop after this many dials. |
| `CALLBACK_BACKOFF_SECONDS` | no | Default 60. Attempt n waits this many seconds times 2^(n-1). |
| `CALLBACK_MACHINE_DETECTION` | no | `DetectMessageEnd` (default) or `Enable`. |
| `CALLBACK_PAUSE_SECONDS` | no | Default 1. Pause before each `<Say>` in the callback. |
| `ADMIN_PASSWORD_HASH` | admin | PBKDF2 hash. Login is denied when this or the session secret is unset. |
| `ADMIN_SESSION_SECRET` | admin | 16+ characters. Signs the admin session cookie. |
| `ADMIN_SESSION_TTL_SECONDS` | no | Default 28800. Admin session lifetime. |
| `ADMIN_LOGIN_MAX_FAILURES` | no | Default 5. Failed logins per address that trip HTTP 429. |
| `ADMIN_LOGIN_WINDOW_SECONDS` | no | Default 900. Window for that failure count. |
| `TRUSTED_PROXY_HOPS` | no | Default 0. When 0, login limits use the socket address. Set to 1 behind Render so the rightmost `X-Forwarded-For` hop is the client. |
| `DATA_RETENTION_DAYS` | no | Default 0 (keep all rows). A positive value deletes terminal requests older than this many days. |

## Not verified against a live call

- Callback Calls parameters (`machine_detection` of `DetectMessageEnd` or `Enable`, `record=False`, `timeout`, `time_limit`, and the status callback events) match the Twilio Calls API and the Python SDK `calls.create` signature. Leaving a message after `machine_end_beep` was not exercised on a live voicemail box. International geo permissions can still reject the callback even when the number is valid E.164.
- A crash after Twilio accepts a callback or target call is covered by a mocked test that persists an attempt token and reconciles it from the status webhook. Listing calls by that token against a live Twilio account was not run.
- Outbound Calls parameters used here (`url`, `status_callback`, `status_callback_event` of initiated/ringing/answered/completed, `timeout`, `time_limit`, `machine_detection="Enable"`, `record=False`) match the Twilio Python SDK `calls.create` signature. `AnsweredBy` values such as `machine_start` and `human` were not exercised on a live call. An answering machine on the target leg is hung up on; that path is mocked. The customer callback plays the script for a machine instead of hanging up.
- ConversationRelay on an outbound call uses the same `<ConversationRelay>` noun and WebSocket messages as the inbound leg. Audio on a real outbound call was not tested.
- ConversationRelay audio, Google voice `en-US-Chirp3-HD-Aoede`, and Deepgram transcription were taken from Twilio's ConversationRelay TwiML reference and were not placed on a live call. Error 64106 means the voice or language is rejected by the account.
- Twilio's WebSocket messages page also says to validate `X-Twilio-Signature` on the socket handshake. This phase authenticates the `setup` event with `callToken`. The handshake header was not implemented.
- One TwiML example shows `<Parameter>` values flattened on the setup JSON. The WebSocket messages page nests them under `customParameters`. The socket accepts both.
- `claude-haiku-4-5` is the configured model id and appears in current Anthropic streaming examples. This repo did not call the live Messages API.
- `applicationReconnect` is left off. A dropped socket ends the call (Twilio 64105) instead of replaying events, which would risk a second approval. Twilio also has its own max-duration error 64104; the app enforces `MAX_CALL_DURATION_SECONDS` separately.
- Text tokens use boolean `interruptible` / `preemptible`, which is what the WebSocket message schema describes. The TwiML attribute uses `any`.

## Open legal and telecom checks

This repository does not claim legal, medical, or telecom compliance. The items below are unverified and have to be confirmed with counsel and with the Twilio account before any call that is not a consented test:

- Call recording consent. Recording is left off. Confirm that stays acceptable for the jurisdictions you call, and that a later change does not start recording without consent.
- AI disclosure. The spoken greeting says this is an AI research prototype and a simulated test. Confirm the wording is enough where you place calls.
- Geographic permissions. Twilio can reject a destination even when the number is valid E.164. Confirm the account's geo permissions before a demo.
- Caller ID. Outbound and callback legs use `TWILIO_PHONE_NUMBER`. Confirm you are allowed to present that number.
- TCPA-style and similar calling rules. Who may be called, at what time, and whether a prior relationship is required, are not implemented as a legal control. The allowlist and the kill switch are technical limits only.
- PHI. Appointment booking refuses symptoms, diagnoses, history, insurance, and identity numbers in the tested phrases. That refusal is not a HIPAA program, a business-associate agreement, or a guarantee that every clinical phrase is caught.

## License

MIT. See [LICENSE](LICENSE).
