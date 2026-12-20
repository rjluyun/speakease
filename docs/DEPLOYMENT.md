# Deploying SpeakEase

SpeakEase runs as one Render web service and one Render Postgres database. The service listens on `0.0.0.0:$PORT` with `--workers 1`. That single process owns the ConversationRelay sockets and the in-process job loop. The filesystem on Render is ephemeral. Requests, call rows, and jobs live in Postgres.

This repository has not been deployed from here, and no live Twilio or Anthropic call has been placed. Treat every live step below as pending until you run it.

Applying `render.yaml` creates billable-or-free resources in your Render account. This document does not create them.

## What the blueprint defines

`render.yaml` at the repo root:

| Resource | Blueprint name | Plan in git | Region |
| --- | --- | --- | --- |
| Web service | `speakease` | `free` | `oregon` |
| Postgres 16 | `speakease-db` | `free` | `oregon` |

The web service sets `numInstances: 1` and `healthCheckPath: /health`. The start command is:

```text
alembic upgrade head && python -m app.seed && uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1
```

`requirements.txt` installs `uvicorn[standard]` and pins `websockets`. Plain `uvicorn` serves HTTP and has no WebSocket stack. ConversationRelay's upgrade is then rejected (`No supported WebSocket library detected`) and `GET /twilio/conversation-relay` is a 404, so the call row stays open.

`alembic upgrade head` runs on every boot. Render's pre-deploy command is documented for paid web services, private services, and background workers ([pre-deploy command](https://render.com/docs/deploys#pre-deploy-command), retrieved 14 Dec 2026). The blueprint stays on `plan: free`, so migrations stay in the start command, which runs on the free plan and on a paid plan. After you move the service to an always-on plan, you can move `alembic upgrade head` to `preDeployCommand` so a failed migration does not replace the running process. Leave `python -m app.seed` in the start command. The seed upserts one active allowlisted test target per scenario from the environment.

`GET /health` returns `{"status":"ok","version":"<app version>"}` and does not query the database. The current package version is `0.6.1`. Render treats any HTTP `2xx` or `3xx` within five seconds as healthy ([health checks](https://render.com/docs/health-checks), retrieved 14 Dec 2026). If migrations fail, the process never listens, and the deploy does not go live.

`DATABASE_URL` is wired with `fromDatabase` `connectionString` (the internal URL). The app rewrites `postgres://` and `postgresql://` to `postgresql+psycopg://`.

`TRUSTED_PROXY_HOPS` is `1`. Admin login limits then use the rightmost `X-Forwarded-For` hop, which is the client Render's edge observed. `0` ignores that header and uses the socket address. On Render that socket is the proxy, so every visitor would share one window.

`EMERGENCY_OUTBOUND_KILL_SWITCH` is `true`. The worker keeps polling and does not dial, and a new inbound approval is refused, until you set this to `false` in the Dashboard. A due unanswered-target retry is closed as unsuccessful instead of remaining pending.

`DATA_RETENTION_DAYS` is `0`, which keeps every row. A positive value deletes `COMPLETED` and `INCOMPLETE` requests older than that many days, with their calls and jobs. In-flight requests and allowlisted targets stay.

Secrets and phone numbers use `sync: false`. Render prompts for those during the first Blueprint create and ignores them on later Blueprint updates ([environment variables](https://render.com/docs/configure-environment-variables), retrieved 14 Dec 2026). Change them later in the Dashboard. Do not commit values.

## Validate the blueprint

Render CLI v2.7.0 or later:

```bash
render blueprints validate render.yaml
```

That command checks YAML, the schema, plans, and regions, and it compares the file with resources already in the selected workspace. It needs `render login` (or `RENDER_API_KEY`) and a workspace. It does not deploy.

Without a workspace, check the file against the public schema:

```text
https://render.com/schema/render.yaml.json
```

Phase 7 ran `render blueprints validate` with Render CLI v2.43.0. The CLI exited because this environment has no Render workspace and was not logged in. No Render resource was created. The same file was then checked with `jsonschema` (Draft 2020-12) against the schema URL above: 0 errors. Re-run the CLI against your workspace before you sync.

## Deploy

1. Push the branch you intend to run. The Blueprint is read from the Git remote, not from an uncommitted file.
2. In the [Render Dashboard](https://dashboard.render.com), create a Blueprint and select this repository. Review the web service and the Postgres instance before you confirm. Both are `plan: free` in git.
3. When prompted, fill every `sync: false` variable. Use the tables below. `PUBLIC_BASE_URL` is not known until Render assigns a hostname. Enter a placeholder `https://` origin if the form requires one, then replace it with the real origin and redeploy. The blueprint service name is `speakease`. Render may append a suffix if that hostname is taken. The origin must be `https` because `APP_ENV=production`.
4. Wait until the deploy is live. Open `https://<host>/health` and confirm `status` is `ok`.
5. In the Twilio console, point the number's voice webhook at `https://<host>/twilio/voice/inbound` (HTTP POST). Details are below.
6. Leave `EMERGENCY_OUTBOUND_KILL_SWITCH=true` until a consenting person is at the allowlisted test number and you are ready to place the three-call flow.

Free web services spin down after 15 minutes without inbound HTTP or WebSocket traffic, and spin-up takes about a minute ([free plan](https://render.com/docs/free), retrieved 14 Dec 2026). A judged call needs the process already awake. Free instance hours are 750 per workspace per month while the service is running. Free Postgres expires 30 days after creation and is then inaccessible unless you upgrade it. After expiry there is a 14-day grace period, then Render deletes the database. The hackathon deadline is 25 Jan 2027 01:00 UTC. A free database created on 14 Dec 2026 expires before that deadline. Create it late enough that the 30 days cover judging, or upgrade it before it expires.

## Environment variables

Every field on `Settings` in `app/config.py` is listed here. The process reads the environment and an optional `.env`. Extra variables are ignored. Invalid required values exit at startup.

Booleans accept `true`/`false`, `1`/`0`, `yes`/`no`, and `on`/`off` (any case), because the settings model uses Pydantic.

Phone values are E.164: a leading `+`, a first digit `1`–`9`, and 8 to 15 digits total. Examples in this repo use the fictional NANP block `+1 555-0100` through `+1 555-0199` (`+15555550100` through `+15555550199`).

### Required to boot

| Variable | Blueprint | Constraints | Purpose |
| --- | --- | --- | --- |
| `PUBLIC_BASE_URL` | `sync: false` | Absolute `http` or `https` origin. No userinfo, path, query, or fragment. `APP_ENV=production` requires `https`. | Origin Twilio signed. Webhook checks rebuild the public URL from this value. |
| `DATABASE_URL` | from `speakease-db` `connectionString` | PostgreSQL or SQLite URL. `postgres://` is rewritten to `postgresql+psycopg://`. | SQLAlchemy and Alembic. |
| `EMERGENCY_OUTBOUND_KILL_SWITCH` | `true` | Required. Blank fails startup. | `true` refuses a new inbound authorization and refuses target and callback dials. Pending first-attempt jobs stay pending. A due unanswered-target retry is not dialed: the request is marked unsuccessful and the customer callback is queued. |
| `TEST_TARGET_PHONE` | `sync: false` | E.164. | Default allowlisted test desk. The seed activates this number for every scenario that has no override. |

### Test-target allowlist

One active test target exists per scenario. `python -m app.seed` reads these variables, upserts that phone, and deactivates any other target for the same scenario. A blank override uses `TEST_TARGET_PHONE`. The worker dials a row only when `is_test_target` and `is_active` are true and `target_type` matches the request.

| Variable | Scenario | Blueprint |
| --- | --- | --- |
| `TEST_TARGET_PHONE_FOOD_ORDER` | `FOOD_ORDER` | `sync: false` |
| `TEST_TARGET_PHONE_SUPPORT_INQUIRY` | `SUPPORT_INQUIRY` | `sync: false` |
| `TEST_TARGET_PHONE_APPOINTMENT_BOOKING` | `APPOINTMENT_BOOKING` | `sync: false` |
| `TEST_TARGET_PHONE_RESTAURANT_RESERVATION` | `RESTAURANT_RESERVATION` | `sync: false` |
| `TEST_TARGET_PHONE_ITEM_AVAILABILITY` | `ITEM_AVAILABILITY` | `sync: false` |

Put a consenting participant's number here only in the Dashboard or a local untracked `.env`. The committed example is `+15555550100`.

### Platform and logging

| Variable | Default | Blueprint | Constraints | Purpose |
| --- | --- | --- | --- | --- |
| `PYTHON_VERSION` | Render's runtime default | `3.12.8` | Render Python runtime pin. Not read by `Settings`. | Interpreter for the build and start commands. |
| `APP_ENV` | `local` | `production` | `local`, `test`, or `production`. | `production` requires an `https` public origin and marks the admin cookie `Secure`. |
| `LOG_LEVEL` | `INFO` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`. | JSON logs on stdout. Phone numbers are masked. `sk-ant-` and bearer tokens are redacted. |
| `VOICE_DEBUG` | `false` | `false` | Boolean. | Per-turn slot log. Off leaves a latency line only. On also logs the masked transcript, extracted fields, merged slots, missing fields, and the question spoken. |

### Twilio and Anthropic

The process boots when these are unset so `/health` can pass. Voice webhooks then fail closed (HTTP 403). Intake asks the caller to repeat when the model key is missing. The worker does not dial until `TWILIO_PHONE_NUMBER` is set and the kill switch is off.

| Variable | Default | Blueprint | Constraints | Purpose |
| --- | --- | --- | --- | --- |
| `TWILIO_ACCOUNT_SID` | unset | `sync: false` | Blank becomes unset. | When set, a webhook `AccountSid` that differs is rejected. |
| `TWILIO_AUTH_TOKEN` | unset | `sync: false` | Blank becomes unset. | Webhook signatures and ConversationRelay `callToken` HMAC. |
| `TWILIO_PHONE_NUMBER` | unset | `sync: false` | E.164 or blank. | Caller ID for the target call and the customer callback. |
| `ANTHROPIC_API_KEY` | unset | `sync: false` | Blank becomes unset. | Claude Haiku for intake and the target leg. The callback does not call the model. |
| `ANTHROPIC_MODEL` | `claude-haiku-4-5` | `claude-haiku-4-5` | String. | Model id. Confirm the key can use it before a live call. This repo has not called the live Messages API. |
| `ANTHROPIC_MAX_TOKENS` | `320` | `320` | Integer 64–800. The Messages call uses at least 320, so a lower configured value cannot cut off the JSON object. | Cap per model call. The client does not retry. A `max_tokens` stop keeps every complete JSON field and drops the unfinished one. |
| `ANTHROPIC_TIMEOUT_SECONDS` | `8` | `8` | Number 1–20. | A slow turn fails closed and is logged with its latency. The client does not retry. |

### Call bounds and the worker

| Variable | Default | Blueprint | Constraints | Purpose |
| --- | --- | --- | --- | --- |
| `WS_TOKEN_TTL_SECONDS` | `120` | `120` | Integer 30–300. | Lifetime of a `callToken`. The token is also single-use. |
| `INBOUND_SILENCE_SECONDS` | `15` | `15` | Number 5–60. | Silence before one check-in, counted only after the agent stops speaking. Also used on the outbound leg. |
| `SILENCE_GRACE_SECONDS` | `3` | `3` | Number 0–30. | Extra wait after playback ends, before that silence window. |
| `INBOUND_SILENCE_PROMPTS` | `1` | `1` | Integer 0–2. | Check-ins before the call ends without approval. One is the default. |
| `OUTBOUND_POLL_SECONDS` | `2` | `2` | Number 0.2–120. | How often the worker looks for a due job. |
| `OUTBOUND_RING_TIMEOUT_SECONDS` | `40` | `40` | Integer 5–600. | Twilio ring timeout for the target call. 40 seconds leaves ringing time after international setup. Busy, no-answer, failed, and canceled arrive as status callbacks. |
| `OUTBOUND_NO_ANSWER_RETRY_SECONDS` | `8` | `8` | Integer 0–300. | Delay before the single retry of a target call that ended `no-answer`. A second `no-answer`, or `busy`, `failed`, or `canceled` on either attempt, is final. |
| `CALLBACK_RING_TIMEOUT_SECONDS` | `40` | `40` | Integer 5–600. | Twilio ring timeout for the customer callback. Same default as the target call so international setup still leaves time to answer. |
| `OUTBOUND_WORKER_ENABLED` | `true` | `true` | Boolean. | `false` leaves jobs pending. The loop does not start. |
| `MAX_CALL_DURATION_SECONDS` | `180` | `180` | Integer 30–900. | Socket cap, and Twilio `time_limit` on target and callback creates. An inbound row still open 60 seconds after this is treated as abandoned when the concurrent cap is checked. |
| `DAILY_REQUEST_CAP` | `25` | `25` | Integer 1–10000. | New inbound calls, and outbound or callback dials, stop after today's count. |
| `MAX_CONCURRENT_CALLS` | `1` | `1` | Integer 1–10. | Open calls across all three legs. A terminal inbound status, the Connect action, or the stale-row sweep above releases a slot. |
| `CALLBACK_MAX_ATTEMPTS` | `2` | `2` | Integer 1–5. | Unanswered callbacks stop after this many dials. |
| `CALLBACK_BACKOFF_SECONDS` | `60` | `60` | Integer 1–3600. | Attempt n waits this many seconds times `2^(n-1)`. |
| `CALLBACK_MACHINE_DETECTION` | `DetectMessageEnd` | `DetectMessageEnd` | `DetectMessageEnd` or `Enable`. | `DetectMessageEnd` waits for the voicemail beep before Twilio fetches the `<Say>` script. |
| `CALLBACK_PAUSE_SECONDS` | `1` | `1` | Integer 1–5. | Pause before each `<Say>` in the callback. |

### Admin, proxy, and retention

| Variable | Default | Blueprint | Constraints | Purpose |
| --- | --- | --- | --- | --- |
| `ADMIN_PASSWORD_HASH` | unset | `sync: false` | `pbkdf2_sha256` hash, at least 100000 iterations. The password itself is never stored. | Login is denied when this or the session secret is unset. |
| `ADMIN_SESSION_SECRET` | unset | `sync: false` | 16–256 characters. | Signs the admin session cookie. |
| `ADMIN_SESSION_TTL_SECONDS` | `28800` | `28800` | Integer 60–604800. | Session lifetime. |
| `ADMIN_LOGIN_MAX_FAILURES` | `5` | `5` | Integer 1–50. | Failures in the window that return HTTP 429. |
| `ADMIN_LOGIN_WINDOW_SECONDS` | `900` | `900` | Integer 30–86400. | Window for that count. |
| `TRUSTED_PROXY_HOPS` | `0` | `1` | Integer 0–8. | Hops from the right of `X-Forwarded-For` used as the login-limit key. Render uses 1. |
| `DATA_RETENTION_DAYS` | `0` | `0` | Integer 0–3650. | `0` keeps every row. A positive value deletes terminal requests older than this. |

## Generate the admin hash

Run this on a machine you trust. The password is read from the terminal and is not printed. The command prints only the hash. Paste that hash into `ADMIN_PASSWORD_HASH`.

```bash
python -m app.admin.passwords
```

Generate a separate session secret. It must be 16 to 256 characters. This prints a secret. Store it only in the Dashboard or a local `.env` that is not committed.

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Until both values are set, `/admin/login` denies every password.

## Twilio number and voice configuration

Buy or choose the number in your own Twilio account. This repository does not purchase numbers. Use that number as `TWILIO_PHONE_NUMBER` (E.164). Do not enable call recording on the number or on the calls. The dialer passes `record=False`. Recording was not turned on in a live account from this repo.

1. Set `PUBLIC_BASE_URL` to the public `https` origin, with no path.
2. Set `TWILIO_AUTH_TOKEN` to that account's auth token, and `TWILIO_ACCOUNT_SID` so a mismatched `AccountSid` is rejected.
3. Phone Numbers → the number → Voice. "A call comes in": Webhook, HTTP POST, `{PUBLIC_BASE_URL}/twilio/voice/inbound`.
4. "Call status changes": Webhook, HTTP POST, `{PUBLIC_BASE_URL}/twilio/voice/inbound/action`. `completed`, `failed`, `busy`, `no-answer`, and `canceled` close the inbound row. `queued`, `initiated`, `ringing`, `answered`, and `in-progress` do not. Target calls set their own status callback to `{PUBLIC_BASE_URL}/twilio/voice/outbound/status`. Customer callbacks set `{PUBLIC_BASE_URL}/twilio/voice/callback/status`. Do not point the number's voice webhook at those URLs.
5. Accept the ConversationRelay predictive and generative AI addendum on the account. The TwiML asks for Google TTS voice `en-US-Chirp3-HD-Aoede` and Deepgram transcription. If a live call fails with Twilio error 64106, compare that voice id with the current ConversationRelay voice list before changing it. That failure mode has not been seen on a live call from this repo.
6. Voice geographic permissions: enable only the countries where the customer and the consenting test target will answer. A valid E.164 number in a disabled country is rejected by Twilio. Confirm this on the account. It has not been exercised live from this repo.
7. Caller ID: outbound and callback legs present `TWILIO_PHONE_NUMBER`. Confirm the account is allowed to present that number.
8. Set `ANTHROPIC_API_KEY`. Confirm `claude-haiku-4-5` is enabled for the key. This repo has not called the live API.

Webhook paths the app serves:

| Leg | Method and path |
| --- | --- |
| Customer answers | `POST /twilio/voice/inbound` |
| Inbound Connect action and call status | `POST /twilio/voice/inbound/action` |
| Customer ConversationRelay | `wss://<host>/twilio/conversation-relay` |
| Target TwiML | `POST /twilio/voice/outbound` |
| Target status | `POST /twilio/voice/outbound/status` |
| Target ConversationRelay | `wss://<host>/twilio/conversation-relay/outbound` |
| Callback TwiML | `POST /twilio/voice/callback` |
| Callback status | `POST /twilio/voice/callback/status` |

The inbound TwiML sets `<Connect action="{PUBLIC_BASE_URL}/twilio/voice/inbound/action" method="POST">`. Twilio POSTs that URL when the ConversationRelay session ends. `SessionStatus` is `ended` (the app sent `end`), `completed` (the caller hung up), or `failed` (the WebSocket never connected, or the session errored). A failed session often still has `CallStatus` `in-progress`. That request closes the inbound row so `MAX_CONCURRENT_CALLS` is released, and the response is `<Hangup/>`. The number's status callback uses the same path and the same signature check against `PUBLIC_BASE_URL`. An approved request stays approved. A request still `IN_PROGRESS` becomes `INCOMPLETE`.

When any leg checks the concurrent cap, an inbound row with no `ended_at` whose start (or created time, if start was never stored) is older than `MAX_CALL_DURATION_SECONDS` plus 60 seconds is marked terminal and is not counted. That covers an action or status callback that never arrived.

The target leg asks Twilio for `machine_detection=Enable` with synchronous AMD (`async_amd` false) so `AnsweredBy` and `MachineDetectionDuration` arrive on the TwiML request. `machine_start` and `machine_end_*` are connected to ConversationRelay, the same as `human` and `unknown`. Only `fax` is hung up. A first target transcript that is clearly a voicemail greeting ends the call unsuccessful and still queues the customer callback. The target number is not dialed again. The callback uses `CALLBACK_MACHINE_DETECTION` (`DetectMessageEnd` by default) and plays the script for a human, `unknown`, or `machine_end_*` result. `fax` counts as a failed callback attempt. Those `AnsweredBy` values were checked with fakes, not on a live answering machine or voicemail box.

## Local database

```bash
DATABASE_URL=postgresql+psycopg://speakease:change-me@localhost:5432/speakease alembic upgrade head
python -m app.seed
```

Alembic reads `DATABASE_URL` itself. Revisions, in order:

| Revision | What it does |
| --- | --- |
| `b565d65e6890` | Initial schema |
| `c4e8b1a09d27` | Nullable `scenario_type` until the caller picks a scenario |
| `d7a1c3e84f02` | `call_transactions.relay_nonce` so a ConversationRelay token cannot be replayed |

SQLite is enough for tests. For a local file, `DATABASE_URL=sqlite:///./speakease.db` works. `*.db` is gitignored.

## Pre-judging checklist

Do this before a judge calls. Items that spend money or need your accounts are yours to run.

1. Upgrade the web service off `plan: free` to an always-on instance. Free web services sleep after 15 minutes without inbound traffic, and spin-up takes about a minute, which is too slow for a voice webhook. The hackathon note calls this the Starter upgrade. The blueprint schema retrieved 14 Dec 2026 still lists a web plan id `starter` and also `0.5c-512mb`. The blueprint spec table from the same day lists `free` and then `0.5c-512mb`. Confirm the always-on plan in the Dashboard. Leave `numInstances` at 1 and `--workers 1`.
2. Confirm the Postgres instance will still exist on 25 Jan 2027 01:00 UTC. A free database expires 30 days after creation. Upgrade it, or create it inside that window.
3. Open `https://<PUBLIC_BASE_URL>/health`. Expect `{"status":"ok","version":"0.6.1"}` or a later version you deployed.
4. Set `PUBLIC_BASE_URL` to that `https` origin. Set the Twilio voice webhook to `POST {PUBLIC_BASE_URL}/twilio/voice/inbound`. Set the number's call status callback to `POST {PUBLIC_BASE_URL}/twilio/voice/inbound/action`.
5. Set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, and `TWILIO_PHONE_NUMBER`. Set `ANTHROPIC_API_KEY`. Confirm geo permissions for the countries you will call, and that the caller ID may be presented.
6. Set `TEST_TARGET_PHONE` (and any per-scenario override) to a handset a consenting participant will answer. Run a deploy so `python -m app.seed` activates that number. Fictional 555-01xx values such as `+15555550100` are for local tests. They are not a desk that will answer.
7. Set caps you can afford: `DAILY_REQUEST_CAP` (blueprint `25`), `MAX_CONCURRENT_CALLS` (blueprint `1`), `MAX_CALL_DURATION_SECONDS` (blueprint `180`), `CALLBACK_MAX_ATTEMPTS` (blueprint `2`).
8. Generate `ADMIN_PASSWORD_HASH` and `ADMIN_SESSION_SECRET`. Confirm `/admin` shows masked phones and no transcript.
9. Keep recording off.
10. Set `EMERGENCY_OUTBOUND_KILL_SWITCH=false` only while that participant is ready. Place one full live flow: customer call, explicit approval, one target call, one callback. Then set the kill switch back to `true` if no further judged calls are imminent.
11. The live flow is unverified until you complete step 10. A passing `pytest` run does not replace it.

Suggested first live script, using a fictional caller name: one large pepperoni for Ada Lovelace, budget 30 dollars (menu estimate 18.50). On the test desk, confirm a total of 18 dollars and an ETA of 25 minutes, with no substitute. The callback is built from the stored outcome. For that confirmation the code speaks: "The order was confirmed. The verified total is 18.00 dollars and the ETA is 25 minutes." It says the scenario intro first and repeats the whole script once. That sentence has not been heard on a live call from this repository.
