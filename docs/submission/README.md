# SpeakEase AI — submission pack

Copy for the Twilio Voice AI Hackathon, Track 1: The Voice AI Agent. Deadline: 26 Jan 2027, 5:00 AM Dubai / 25 Jan 2027 01:00 UTC.

A live Twilio call and a live Anthropic call have not been placed from this repository. Descriptions below match the code and the mocked tests. They are not a report of a judged live demo. Judge steps are in [JUDGE_TESTING.md](JUDGE_TESTING.md). The demo outline is in [DEMO_SCRIPT.md](DEMO_SCRIPT.md).

Replace every `<PLACEHOLDER>` before you publish. Do not invent the Twilio number, the Render hostname, or a real participant's phone number in the public text.

## Title

SpeakEase AI

## Tagline

One approved request, one call to the business, one callback with what was actually confirmed.

## Short description

SpeakEase is a phone-only voice agent that takes a bounded request from a shy caller, places a single allowlisted call to the business, and calls the customer back with the verified outcome.

## Long description

SpeakEase is a phone proxy for people who freeze when they have to call a restaurant, a clinic desk, a support line, or a shop. The caller never has to negotiate with the business. They talk only to SpeakEase, hear a summary of a bounded request, and say yes before anything is dialed.

That approval starts one outbound call to an allowlisted test desk. SpeakEase states the approved request, and the server — not the model — decides whether the result is confirmed, unsuccessful, or uncertain. SpeakEase then calls the customer back and speaks that stored result. The callback is a fixed script, played twice, with no second conversation and no language model.

Five scenarios share this engine: a fictional pizza order inside a budget, a support question, an appointment window, a restaurant reservation, and an item-availability check. Payments, account changes, deposits, and clinical detail are refused. Nothing in the current build places a real order or a real booking.

## Problem

Phone calls are still how a lot of ordinary errands get done, and a lot of people avoid them. Anxiety, a stutter, or simply not wanting a confrontation is enough to skip the call: the pizza never gets ordered, the appointment window never gets asked, the stock is never checked. Typing into a chat bot does not help when the business only answers the phone.

Handing the whole conversation to a general model is the wrong fix. The model can invent a confirmation, agree to a higher price, collect a card number, or dial a number the caller never approved.

## Solution

SpeakEase splits the errand into three calls on one engine.

1. The customer calls the Twilio number. ConversationRelay collects one scenario. The server validates every field against that scenario's bounds. The caller hears the summary and must approve it.
2. An in-process worker places one call to the allowlisted test target for that scenario. The same bounds decide `CONFIRMED`, `UNSUCCESSFUL`, or `UNCERTAIN`. A failed or unclear target call is not dialed again.
3. The worker calls the customer back and speaks only the stored outcome.

A kill switch, a daily cap, a concurrency cap, and a max duration sit in front of the dials. Recording is off. The admin page is read-only and masks phone numbers.

## How Twilio is used

| Twilio product | Where it shows up |
| --- | --- |
| Programmable Voice | Inbound webhook `POST /twilio/voice/inbound`. Outbound target and customer callback via the Calls API. |
| ConversationRelay | Customer intake and the target conversation. The per-call token travels in TwiML `<Parameter>`, not on the WebSocket URL. |
| Status callbacks | Target: `/twilio/voice/outbound/status`. Callback: `/twilio/voice/callback/status`. Events: initiated, ringing, answered, completed. Duplicate callbacks do not create a second job or a second dial. |
| Machine detection | Target leg: `machine_detection=Enable`. An `AnsweredBy` of `machine*` or `fax` hangs up and is `UNSUCCESSFUL`. Callback leg: `DetectMessageEnd` by default, so the `<Say>` script can be left after the beep. `Enable` is the other accepted setting. |
| TwiML `<Say>` and `<Pause>` | The customer callback. No ConversationRelay and no model on that leg. |
| Recording | `record=False` on create. Do not enable recording on the number. |
| Request signatures | `X-Twilio-Signature` on the voice webhooks, checked against `PUBLIC_BASE_URL`. |

Geographic permissions and caller ID are account settings the owner must confirm. They are described in [../DEPLOYMENT.md](../DEPLOYMENT.md). They have not been exercised on a live call from this repo.

Audio, the Google voice id `en-US-Chirp3-HD-Aoede`, Deepgram transcription, and the `AnsweredBy` values above were implemented from Twilio's documented TwiML and the Python SDK, and covered with fakes. They are unverified on a live call.

## Innovation

The product is a pluggable bounded-autonomy Scenario Registry on one three-call engine.

Each scenario registers its payload model, outcome model, validators, and the sentences SpeakEase is allowed to say. The core worker, the job idempotency keys, the kill switch, and the callback leg do not grow a new branch for a new errand. The model may propose fields. It cannot choose the phone number, skip the explicit yes, or declare the outcome. `CONFIRMED` is a server decision that the target's answer still fits the budget, window, party size, stock, or ticket the customer approved.

That is the difference from a single open-ended voice agent: the same phone flow can host a sixth scenario without a second dialer, and the sixth scenario still cannot spend money or leave the bounds. The extension steps are in the repository README.

## Tech stack

- Python, FastAPI, uvicorn (`--workers 1`)
- Twilio Programmable Voice, ConversationRelay, status callbacks, machine detection
- Anthropic Claude Haiku (`claude-haiku-4-5`) for extraction on the customer and target legs
- PostgreSQL, SQLAlchemy, Alembic
- One Render web service and Render Postgres (`render.yaml`)
- Server-rendered read-only `/admin`

## Challenges

- Render terminates TLS, so the app sees `http://` while Twilio signs `https://`. Signature checks rebuild the URL from `PUBLIC_BASE_URL` and accept `X-Forwarded-Proto` only when the host matches.
- WebSocket sessions and the outbound worker have to share one process. A second uvicorn worker would split them. Job claims still use a database lock.
- A crash after Twilio accepts a call must not dial a second time. The worker stores an attempt token before the create, and a restart reconciles or closes that attempt. This path is tested with fakes, not by killing a live process.
- The target leg and the callback leg want opposite machine-detection behavior: hang up on a machine at the business, leave the script on the customer's voicemail.
- Withheld caller ID must not be dialed back. The callback skips `anonymous` and the legacy keypad spellings.
- Prompt text from either party is untrusted. Phone numbers, budgets, and outcomes in model JSON are dropped unless the server's own checks accept them.

## What's next

These are not built. They are the follow-ups after a consented live test:

- Run the three-call flow on a real Twilio number and a consenting test desk, and fix whatever the live account rejects (voice id, geo permissions, model id).
- Counsel review of the open legal and telecom list in the README before any call that is not a consented test.
- More scenarios through the registry, still on the same three-call engine, still without payments.
- A retention window above zero once the owner decides how long request rows should remain.
- An always-on Render instance for the judging window, and a public repository before submission.

## Placeholders

| Token | Meaning |
| --- | --- |
| `<TEST_NUMBER>` | The Twilio number judges call. E.164. Publish this only when you want it called. |
| `<PUBLIC_BASE_URL>` | `https` origin of the Render service, no path. |
| `<TEST_TARGET_PHONE>` | Allowlisted handset a consenting participant will answer. |
| `<ADMIN_URL>` | `<PUBLIC_BASE_URL>/admin` |
