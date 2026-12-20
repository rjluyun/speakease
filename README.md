# SpeakEase AI

**An AI voice agent that makes the call, so shy customers don't have to.**
Twilio Voice AI Hackathon · Track 1 — The Voice AI Agent

SpeakEase is a phone-only AI proxy for people who get anxious about calling.
The customer calls SpeakEase, describes one bounded request, and approves the
read-back. SpeakEase then calls the other side, identifies itself immediately
as an AI research prototype, makes only the approved request, and calls the
customer back with an honest result: **CONFIRMED**, **UNSUCCESSFUL**, or
**UNCERTAIN**. It never fakes a success — the backend state machine, not the
language model, decides the outcome.

## Judges: try it in one call

Call **+1 572-223-3343** and say in one sentence, for example:

> "Check if black wireless headphones are in stock, one pair, up to $50, hold today under Alex."

Approve the read-back, hang up, and wait for the callback with the result.
Please call only this official test number, and use fictional details only.

Demo video (2:41): https://youtu.be/QoNGygvOtww
(Store Item Check shown as a full live call; Restaurant Reservation as a
clearly labeled simulated walkthrough of the same loop.)

Food ordering, appointment booking, store item-availability checking,
restaurant reservation, and support inquiry — and many more everyday calls —
share the same request lifecycle. Each scenario is bounded, with explicit
refusals (for example: no payments, no medical details, no reservation
deposits, no item substitutes or prepayment, no account changes).

## Safety and honesty (testing phase)

- Outbound calls go only to a **fictional, allowlisted test desk** operated by
  a consenting test participant. All names, numbers, and request details in
  testing are fictional.
- **No payments are processed and no real orders or bookings are placed.**
- SpeakEase identifies itself as an AI research prototype on every outbound
  call. Recording is off by default; demo calls were recorded only with the
  consent of all participants.
- The model cannot choose a phone number, skip approval, or override a
  refusal. Every field, budget, and time window is validated deterministically
  on the server, and an emergency kill switch can stop all outbound dialing.
- Stack: Twilio Voice + ConversationRelay, Claude Haiku (`claude-haiku-4-5`),
  Python/FastAPI, deployed on Render. The live deployment uses a small local
  database file for request/job state — enough for this bounded, allowlisted
  test, with the known trade-off that a redeploy or restart clears that
  history. **611 automated tests** cover inbound, outbound, callback, admin,
  scenarios, jobs, state transitions, and security, with no live Twilio or
  Anthropic calls in the test suite. Live end-to-end calls have been tested;
  conversation polish is in progress.

## The three calls

1. **Customer intake.** Twilio posts to `/twilio/voice/inbound`. ConversationRelay carries the conversation. The greeting says this is an AI research prototype and a simulated test. The caller picks one scenario, hears a summary of the validated fields, and must say an explicit yes. Approval stores the payload, links the active allowlisted test target, and enqueues one `TARGET_OUTBOUND` job (`target-outbound:{request_id}`). A hang-up before approval is `INCOMPLETE` and enqueues nothing.
2. **Target call.** The worker dials only that target's phone number. Twilio still reports answering-machine detection, but `machine_start` and `machine_end_*` are connected to ConversationRelay the same way a human or `unknown` answer is. Only `fax` is hung up. If the target's first words are a voicemail greeting, the call ends unsuccessful and the customer callback still runs. If the first attempt ends `no-answer`, SpeakEase waits `OUTBOUND_NO_ANSWER_RETRY_SECONDS` (default 8) and places one retry. A second `no-answer`, or `busy`, `failed`, or `canceled` on either attempt, is final. The opening line states the approved request. `CONFIRMED` requires an explicit confirmation that still fits the approved bounds. A repeat status callback does not dial again.
3. **Customer callback.** The same worker dials `requests.customer_phone` and speaks a fixed script from the stored outcome. There is no model on this leg. The script plays twice, with a pause before each `<Say>`. `DetectMessageEnd` is the default so a voicemail beep can finish before Twilio fetches that TwiML. Withheld caller ID is skipped.

`EMERGENCY_OUTBOUND_KILL_SWITCH=true` refuses a new approval and refuses both dials. Pending first-attempt jobs stay pending. A due unanswered-target retry is not dialed; that request is marked unsuccessful and the customer callback is queued.

## Scenarios

| Scenario | Bounds |
| --- | --- |
| `FOOD_ORDER` | Fixed fictional pizza menu (Margherita, Pepperoni, Veggie Supreme; small, medium, large). Estimated total must stay within `authorized_budget`. Extras and payments are refused. Large pepperoni is 18.50. |
| `SUPPORT_INQUIRY` | One approved question plus a short fictional reference id. Account changes and fees are refused. |
| `APPOINTMENT_BOOKING` | General consultation type inside an approved date/time window. Symptoms, diagnoses, history, insurance, and ID numbers are refused. |
| `RESTAURANT_RESERVATION` | Party size and an approved date/time window. Deposits are refused. |
| `ITEM_AVAILABILITY` | Item, variant, quantity, optional max price, optional same-day hold under a fictional name. Prepayment and substitutes are refused. |

Prices on the pizza menu are estimates used as a budget ceiling. The app does not place a real order, booking, or payment.

## Architecture

```mermaid
flowchart TB
  subgraph phones [Phones]
    Customer[Customer phone]
    Target[Allowlisted test target]
  end
  subgraph twilio [Twilio]
    Voice[Programmable Voice]
    Relay[ConversationRelay]
    Status[Status callbacks]
    AMD[Machine detection]
  end
  subgraph render [Render web service, one process]
    API[FastAPI webhooks and sockets]
    Worker[asyncio job worker]
    Registry[Scenario Registry]
    Admin["/admin read-only"]
  end
  DB[(Local database file)]
  Haiku[Claude Haiku]

  Customer -->|call 1| Voice
  Voice --> API
  API --> Relay
  Relay --> API
  API --> Haiku
  API --> Registry
  API --> DB
  Worker --> DB
  Worker -->|call 2| Voice
  Voice --> Target
  Target --> Relay
  Voice --> Status
  Status --> API
  AMD --> Voice
  Worker -->|call 3 Say script| Voice
  Voice --> Customer
  Admin --> DB
```

```mermaid
sequenceDiagram
  actor Customer
  participant Twilio
  participant App as SpeakEase
  participant Haiku as Claude Haiku
  participant DB as Database
  actor Desk as Test target

  Customer->>Twilio: Call 1 to the Twilio number
  Twilio->>App: POST /twilio/voice/inbound
  App->>DB: IN_PROGRESS request
  App-->>Twilio: ConversationRelay TwiML and callToken
  Twilio->>App: WebSocket setup and speech
  App->>Haiku: Extract a scenario and fields
  App->>Customer: Server-built summary
  Customer->>App: Explicit yes
  App->>DB: AUTHORIZED and one TARGET_OUTBOUND job
  App->>Twilio: Call 2 to the allowlisted number
  Twilio->>Desk: Ring, then ConversationRelay
  App->>DB: COMPLETED with CONFIRMED, UNSUCCESSFUL, or UNCERTAIN
  App->>Twilio: Call 3 back to the customer
  Twilio->>Customer: Pause, Say, Pause, Say
```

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

`COMPLETED` requires an outcome of `CONFIRMED`, `UNSUCCESSFUL`, or `UNCERTAIN`. `AUTHORIZED` and later statuses require a `scenario_type`. `callback_status` moves on its own: `PENDING`, `IN_PROGRESS`, `SENT`, `FAILED`, or `SKIPPED`.

## Layout

```text
app/                 FastAPI app, config, models, state machine, jobs, worker
app/admin/           Read-only /admin login, session, and queries
app/scenarios/       Scenario Registry and the five scenarios
app/voice/           Inbound, outbound, and callback legs
alembic/             Migrations
tests/               pytest, with Twilio and Haiku faked
render.yaml          Single-instance web service
docs/DEPLOYMENT.md   Deploy steps, env vars, Twilio, pre-judging checklist
```

## Scenario Registry

`app/scenarios/registry.py` holds a `Scenario` for each enum value: description, intake and outbound prompts, payload and outcome models, `validate_payload`, `validate_outcome`, `summarize_outbound`, and `summarize_callback`. Importing `app.scenarios` registers all five modules. Orchestration looks up the registry. It does not branch on a scenario name to decide whether a confirmation is inside the bounds.

Spoken intake summaries, a few outbound clarification lines, and the admin row summary still have per-scenario branches. Adding a sixth scenario means updating those call sites as well as the registry.

### Add a sixth scenario

1. Add a member to `ScenarioType` in `app/enums.py`. The value is the string stored in the database, for example `PACKAGE_PICKUP`.
2. Widen the SQL checks. `ck_targets_target_type` and `ck_requests_scenario_type` list the five names in `app/models.py` and in Alembic (`c4e8b1a09d27` for the nullable request check). Add a new revision that drops and recreates those checks. Do not edit a revision that has already shipped. Update the `CheckConstraint` strings in `app/models.py` so they match.
3. Add `app/scenarios/<name>.py`. Define payload and outcome models with `extra="forbid"`. Implement `validate_payload` and `validate_outcome` so a confirmation outside the approved bounds raises. Implement `summarize_outbound` and `summarize_callback` from stored fields only. Call `registry.register(...)`.
4. Import that module from `app/scenarios/__init__.py`.
5. Optional phone override: add `test_target_phone_<lower_enum>` to `Settings` and to `_OPTIONAL_PHONE_FIELDS` in `app/config.py`. `phone_for_scenario` already reads `test_target_phone_{scenario.value.lower()}`.
6. Add a display name in `TARGET_NAMES` in `app/seed.py`.
7. Add the env var to `.env.example` and to `render.yaml` with `sync: false`.
8. Teach the phone path to collect the new fields. The registry does not do this by itself:
   - `DISCLOSURE` and `_HINTS` in `app/voice/twiml.py`
   - `_REQUIRED`, `_LABELS`, `ASK_SCENARIO`, and the summary branches in `app/voice/intake.py`
   - Clarification lines and `_fields_from_speech` in `app/voice/outbound_turn.py`
   - The summary map and the filter error "five scenarios" in `app/admin/dashboard.py`
9. Add tests for payload rejection, a confirmed outcome inside the bounds, an intake approval that enqueues one job, and the callback sentence.

Keep payments, account changes, and clinical detail out of the new validators the same way the existing scenarios do. The model is not allowed to supply a phone number, skip approval, or set the outcome.

## Local setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`. Required at startup: `PUBLIC_BASE_URL`, `DATABASE_URL`, `EMERGENCY_OUTBOUND_KILL_SWITCH`, and `TEST_TARGET_PHONE` (E.164). The process exits if any of those are missing or invalid. `APP_ENV=production` additionally requires an `https` origin.

The voice webhook also needs `TWILIO_AUTH_TOKEN`. Intake needs `ANTHROPIC_API_KEY`. The process still boots without them so `/health` can pass. The webhook then returns 403 and does not open a socket.

```bash
alembic upgrade head
python -m app.seed
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

`GET /health` returns `{"status":"ok","version":"0.6.1"}`. Use `--workers 1` locally as well. A second worker would split the sockets from the job loop.

`python -m app.seed` upserts one active fictional test target per scenario. A later run with a different phone deactivates the previous number for that scenario.

## Environment variables

The full reference, including ranges, the kill switch, caps, retention, admin secrets, and the per-scenario allowlist, is in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

| Variable | Required to boot | Purpose |
| --- | --- | --- |
| `PUBLIC_BASE_URL` | yes | Public http(s) origin, no path |
| `DATABASE_URL` | yes | PostgreSQL or SQLite URL |
| `EMERGENCY_OUTBOUND_KILL_SWITCH` | yes | `true` blocks new approvals and both dials |
| `TEST_TARGET_PHONE` | yes | Default E.164 allowlist number |

Copy `.env.example` for the rest. Never commit `.env`.

## Database migrations

Alembic reads `DATABASE_URL` directly. Render's `postgres://` URLs are rewritten to `postgresql+psycopg://`.

```bash
DATABASE_URL=postgresql+psycopg://speakease:change-me@localhost:5432/speakease alembic upgrade head
```

| Revision | Change |
| --- | --- |
| `b565d65e6890` | Initial schema |
| `c4e8b1a09d27` | `scenario_type` stays null until the caller picks a scenario |
| `d7a1c3e84f02` | `relay_nonce` on `call_transactions` so a setup token is single-use |

On Render, `alembic upgrade head` runs in the start command before uvicorn. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for why that is the start command on the free plan, and how to move it to a pre-deploy command after an always-on upgrade.

## Twilio

Use a Twilio number you already have. Leave call recording off.

1. Set `PUBLIC_BASE_URL` to the public origin Twilio calls, with no path, for example `https://speakease.onrender.com`.
2. Set `TWILIO_AUTH_TOKEN`, and `TWILIO_ACCOUNT_SID` if the webhook should require a matching `AccountSid`.
3. Phone Numbers → the number → Voice. "A call comes in": Webhook, HTTP POST, `{PUBLIC_BASE_URL}/twilio/voice/inbound`.
4. Leave the number's status callback empty. Target calls use `{PUBLIC_BASE_URL}/twilio/voice/outbound/status`. Customer callbacks use `{PUBLIC_BASE_URL}/twilio/voice/callback/status`.
5. Accept the ConversationRelay predictive and generative AI addendum. The TwiML asks for Google voice `en-US-Chirp3-HD-Aoede` and Deepgram. Twilio error 64106 means the voice or language was rejected. That error was not observed in live testing.
6. Enable geographic permissions only for the countries you will actually call. Set `TWILIO_PHONE_NUMBER` to the caller ID you are allowed to present.
7. Set `ANTHROPIC_API_KEY`. Confirm `ANTHROPIC_MODEL` (`claude-haiku-4-5` by default) is enabled on the key before a live call.

Signature checks rebuild the URL from `PUBLIC_BASE_URL`. Behind Render the app sees `http://` while Twilio signs `https://`. `X-Forwarded-Proto: https` upgrades the scheme when the host matches `PUBLIC_BASE_URL`. A forwarded host that names a different site is ignored.

The longer console notes, geo permissions, and the pre-judging checklist are in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

## Tests

```bash
python3 -m pytest -q
```

Tests use SQLite. Twilio signatures are produced with `twilio.request_validator.RequestValidator`. Haiku is a scripted stream. Nothing in the suite calls Twilio or Anthropic.

Job claiming on SQLite uses one atomic update so two connections cannot take the same row. PostgreSQL uses `SELECT ... FOR UPDATE SKIP LOCKED`.

## Security and privacy

- Webhooks check `X-Twilio-Signature` against the reconstructed public URL, including the query string.
- ConversationRelay `callToken` values are HMAC-bound to one CallSid and one leg, expire, and are single-use. The nonce is stored on the call row.
- The kill switch blocks a new authorization and both dials. A due unanswered-target retry is not placed.
- `DAILY_REQUEST_CAP`, `MAX_CONCURRENT_CALLS`, `MAX_CALL_DURATION_SECONDS`, `ANTHROPIC_MAX_TOKENS`, `ANTHROPIC_TIMEOUT_SECONDS`, and `CALLBACK_MAX_ATTEMPTS` bound cost. The model client does not retry. A configured `ANTHROPIC_MAX_TOKENS` below 320 is raised to 320 on the API call so a short cap cannot cut off intake.
- Outbound dials only an active `is_test_target` row whose type matches the scenario.
- `/admin` is read-only. Login needs `ADMIN_PASSWORD_HASH` (PBKDF2-HMAC-SHA256, at least 100000 iterations) and `ADMIN_SESSION_SECRET`. The cookie is signed, `HttpOnly`, and `SameSite=Lax`, with `Path=/admin`. Failed logins are limited per client. `TRUSTED_PROXY_HOPS=1` on Render uses the rightmost `X-Forwarded-For` hop. `0` uses the socket address and ignores that header.
- Logs mask phone numbers and redact `sk-ant-` and bearer tokens. The admin page masks numbers and does not render transcripts, call SIDs, or the password hash.
- `DATA_RETENTION_DAYS` of `0` keeps every row. A positive value deletes terminal requests older than that many days. In-flight requests and targets stay.
- Call recording is off (`record=False` on create).

Generate the admin hash with `python -m app.admin.passwords`. Generate the session secret with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.

## Limitations

- Live end-to-end calls have been tested (December 2026); conversation polish is in progress — the agent can still occasionally re-ask for a detail or miss what was said. Some edge paths below (voicemail/machine detection variants, geographic permissions) remain exercised only with fakes.
- One uvicorn worker and one instance. A second process would split sockets from the job loop.
- A free Render web service spins down after 15 minutes without inbound traffic. Judging needs an always-on instance. See the checklist in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).
- Inbound duration is enforced in the socket. The customer places that call, so the app cannot set Twilio `time_limit` when the inbound call is created. Target and callback creates do pass `time_limit`.
- PHI and payment checks are phrase and pattern lists. They are not a compliance program.
- `DATA_RETENTION_DAYS` leaves in-flight requests in place until they reach `COMPLETED` or `INCOMPLETE`.
- The WebSocket handshake does not check `X-Twilio-Signature`. The `setup` message is authenticated with `callToken`.
- `applicationReconnect` is off. A dropped socket ends the call instead of replaying events, which would risk a second approval.

## Live-call notes and remaining unverified paths

- Callback Calls parameters (`machine_detection` of `DetectMessageEnd` or `Enable`, `record=False`, `timeout`, `time_limit`, and the status callback events) match the Twilio Calls API and the Python SDK `calls.create` signature. Leaving a message after `machine_end_beep` was not exercised on a live voicemail box. International geo permissions can still reject the callback even when the number is valid E.164.
- A crash after Twilio accepts a callback or target call is covered by a mocked test that persists an attempt token and reconciles it from the status webhook. Listing calls by that token against a live Twilio account was not run.
- Outbound Calls parameters used here (`url`, `status_callback`, `status_callback_event` of initiated/ringing/answered/completed, `timeout`, `time_limit`, `machine_detection="Enable"`, `async_amd=False`, `record=False`) match the Twilio Python SDK `calls.create` signature. `AnsweredBy` values such as `machine_start` and `human` were not exercised on a live call. A `machine_*` result on the target leg is connected to the AI relay; only `fax` is hung up. That path is mocked. The customer callback plays the script for a machine instead of hanging up.
- ConversationRelay on an outbound call uses the same `<ConversationRelay>` noun and WebSocket messages as the inbound leg. Outbound ConversationRelay audio has since been exercised in live end-to-end test calls.
- ConversationRelay audio, Google voice `en-US-Chirp3-HD-Aoede`, and Deepgram transcription were exercised in live end-to-end test calls. Error 64106 means the voice or language is rejected by the account.
- Twilio's WebSocket messages page also says to validate `X-Twilio-Signature` on the socket handshake. This phase authenticates the `setup` event with `callToken`. The handshake header was not implemented.
- One TwiML example shows `<Parameter>` values flattened on the setup JSON. The WebSocket messages page nests them under `customParameters`. The socket accepts both.
- `claude-haiku-4-5` is the configured model id, exercised in live end-to-end test calls.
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
