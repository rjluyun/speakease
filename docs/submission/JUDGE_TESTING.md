# Judge testing

Call `<TEST_NUMBER>` only. That number is the Twilio number the owner configures as `TWILIO_PHONE_NUMBER` and as the voice webhook for `{PUBLIC_BASE_URL}/twilio/voice/inbound`. The owner fills the placeholders in [README.md](README.md) before submission. If `<TEST_NUMBER>` is still a placeholder, the live path is not ready.

This flow has not been executed on a live Twilio or Anthropic account from this repository. `pytest` covers it with fakes. A failed live call means the live account or the cold start is still unverified. It does not mean the mocked suite failed.

## Rules for the test

- Call `<TEST_NUMBER>` only. Do not ask SpeakEase to dial a restaurant, clinic, shop, or any number you choose. The outbound leg can dial only the allowlisted test target seeded from `TEST_TARGET_PHONE` or a per-scenario override.
- The test target is fictional or a consenting participant at `<TEST_TARGET_PHONE>`. There is no payment, no real order, and no real booking.
- Do not speak symptoms, diagnoses, insurance, identity numbers, card numbers, or a request to charge a fee. The appointment scenario refuses the clinical phrases it knows. That refusal is not a medical-records system.
- Leave recording off. The app creates calls with `record=False`. Record a demo of your own handset only with the consent of everyone on the recording.
- Your phone must send a normal E.164 caller ID. Withheld, `anonymous`, or restricted caller ID is not called back.
- One judged attempt at a time. The blueprint cap is `MAX_CONCURRENT_CALLS=1`.

## Before you dial

The owner should already have completed the pre-judging checklist in [../DEPLOYMENT.md](../DEPLOYMENT.md):

- The web service is always-on. A free Render service sleeps after 15 minutes idle and takes about a minute to wake, which drops a voice webhook.
- `GET <PUBLIC_BASE_URL>/health` returns `{"status":"ok",...}`.
- `EMERGENCY_OUTBOUND_KILL_SWITCH` is `false` only while a person is ready at `<TEST_TARGET_PHONE>`. When the switch is `true`, SpeakEase will not approve a new request and will not dial.
- Geo permissions on the Twilio account include the countries for your handset and the test desk.

## Food-order script

Use a fictional name. Ada Lovelace in the lines below is a script name, not a customer record.

1. Call `<TEST_NUMBER>` from your phone. You should hear that this is SpeakEase, an AI research prototype, and a simulated test, and that it cannot place real orders, bookings, payments, or take medical details.
2. Say you want one large pepperoni for Ada Lovelace with a budget of 30 dollars. The summary should mention Pepperoni and an estimated total of 18.50 dollars. Say "Yes, I approve."
3. SpeakEase hangs up. The worker calls `<TEST_TARGET_PHONE>` only. The person at that phone hears an automated simulated-test disclosure and the approved order.
4. On the test desk, say the total is 18 dollars, the ETA is 25 minutes, and that it is confirmed. Do not offer a substitute or a card charge.
5. Your phone should ring. The callback is not a conversation. You should hear a short pause, then a statement that the order was confirmed, the verified total is 18.00 dollars, and the ETA is 25 minutes, then a pause and the same script again.

The confirmed sentence is built in code as: "The order was confirmed. The verified total is 18.00 dollars and the ETA is 25 minutes." Hearing it on a live call is still pending the first live test.

## What a pass looks like

On `<ADMIN_URL>` (read-only, after the owner logs in):

- The request is `COMPLETED` with outcome `CONFIRMED`.
- Three legs are listed: customer inbound, target outbound, customer callback.
- Phone numbers are masked. Transcripts and call SIDs are not shown.

If you hang up before saying yes, the request should be `INCOMPLETE` and there should be no outbound call.

If the test desk never gives a clear yes, the callback should say the outcome could not be verified. The outcome stays `UNCERTAIN`. There is still one target call.

## Other scenarios

The same three calls apply. Stay inside the bounds.

| Scenario | What to ask | What to avoid |
| --- | --- | --- |
| `SUPPORT_INQUIRY` | One question and a short fictional reference id that contains a letter. | Account changes, password resets, fees. |
| `APPOINTMENT_BOOKING` | A general checkup for a fictional name inside a date and time window you state in UTC. | Symptoms, diagnoses, history, insurance, ID numbers. |
| `RESTAURANT_RESERVATION` | A party size and a date and time window. | Deposits. |
| `ITEM_AVAILABILITY` | An item, a quantity, and optionally a max price. | Prepayment and substitutes. |

## If the call fails

| What you observe | Likely cause | Who fixes it |
| --- | --- | --- |
| Ring with no answer, or a long silence then a drop | The free instance is asleep, or `PUBLIC_BASE_URL` does not match the webhook. | Owner. See the deployment checklist. |
| A spoken refusal and a hang-up before any questions | Daily cap, concurrency cap, or the kill switch blocked a new approval. | Owner. |
| Intake works, then nothing calls the test desk | Kill switch is still `true`, `TWILIO_PHONE_NUMBER` is unset, or the seed did not activate `<TEST_TARGET_PHONE>`. | Owner. |
| The test desk rings and the callback never comes | Geo permissions, withheld caller ID, or the target outcome was not stored. | Owner, with the participant still on `<TEST_TARGET_PHONE>`. |

Do not retry in a tight loop. `CALLBACK_MAX_ATTEMPTS` is 2, and `DAILY_REQUEST_CAP` is 25 in the blueprint.
