# Demo video outline

Target length: 2 minutes 50 seconds. Under 3 minutes.

The first picture and the first sound are a live phone call. No title card before the call. Record this only after the pre-judging checklist in [../DEPLOYMENT.md](../DEPLOYMENT.md) has been run, including one successful three-call pass. Until that pass exists, this file is a shot list, not a claim that the live path has been filmed.

Everyone who is recorded — the caller and the person at `<TEST_TARGET_PHONE>` — has agreed to be recorded. SpeakEase itself leaves Twilio recording off. The video is a camera or screen capture of the handsets, plus a screen recording of the README diagram and `/admin`.

Use the fictional food-order script in [JUDGE_TESTING.md](JUDGE_TESTING.md). Do not place a real order, take payment, or speak clinical detail.

## Shot list

| Time | Picture | Sound |
| --- | --- | --- |
| 0:00–0:15 | Close-up of a handset already calling `<TEST_NUMBER>`. The call connects inside this window. No slides. | Live disclosure as soon as audio starts: SpeakEase, an AI research prototype, a simulated test call. |
| 0:15–0:40 | Same handset. Caller asks for one large pepperoni for Ada Lovelace, budget 30 dollars. | SpeakEase repeats Pepperoni and the 18.50 dollar estimate and asks for approval. |
| 0:40–0:48 | Caller says "Yes, I approve." The call ends. | The goodbye that the approval was recorded and the test desk is next. |
| 0:48–1:20 | Second handset, `<TEST_TARGET_PHONE>`, rings and is answered by the consenting participant. | Live automated disclosure, then the approved order. Participant: "Confirmed. 18 dollars. ETA 25 minutes." No substitute. |
| 1:20–1:40 | Cut back to the first handset as it rings. | Callback, not a conversation: pause, confirmed total 18.00 dollars, ETA 25 minutes, pause, the same script again. |
| 1:40–2:05 | Screen: the architecture diagram in the README (three calls, registry, Twilio, Postgres, one Render process). | Voiceover: one approval, one allowlisted call, one spoken outcome. Five scenarios, one engine. |
| 2:05–2:25 | Screen: `/admin` for this request. `COMPLETED`, `CONFIRMED`, three legs, masked numbers. | Voiceover: the dashboard is read-only. Numbers are masked. No transcript. |
| 2:25–2:40 | Screen: `render.yaml` lines for `--workers 1`, `EMERGENCY_OUTBOUND_KILL_SWITCH`, and `DAILY_REQUEST_CAP`. | Voiceover: one process, a kill switch, and a daily cap. Recording stays off. |
| 2:40–2:50 | End card: "Simulated test. Call `<TEST_NUMBER>` only. No payments." | No extra music bed over the last live sentence. The card can be silent. |

## What to cut if you run long

Cut the `render.yaml` shot (2:25–2:40) first. Keep the opening live call, the target confirmation, the callback, and the admin row. The live call has to be audible before 0:15 even if you trim later shots.

## What not to show

- The Twilio auth token, the Anthropic key, `ADMIN_PASSWORD_HASH`, or `ADMIN_SESSION_SECRET`.
- A full unmasked phone number. If a handset screen shows the caller's own number, cover it or film after the call has connected.
- A real business, a card, a checkout page, or a medical detail.
- A claim that the live integration was tested before the owner has actually completed the checklist.

## Voiceover lines you can read

These are optional. The live calls carry the first 1:40.

"SpeakEase takes the call for someone who does not want to make it. The caller approves a bounded request. SpeakEase places one call to an allowlisted desk. Then it calls back with the verified result, and only that result."

"The same three calls cover a food order, a support question, an appointment window, a reservation, and a stock check. The server decides the outcome. The model does not."
