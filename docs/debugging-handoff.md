# Debugging handoff: conv-relay-scheduling

Last updated 2026-12-07. Everything needed to continue debugging and tuning this app in a fresh session. Read this first. Related docs:
- [conversational-voice-agent.md](conversational-voice-agent.md): architecture overview and lessons, the basis for a blog post;
- [turn-controller.md](turn-controller.md): controller rules and design rationale;
- [voice-agent-framework.md](voice-agent-framework.md): the framework proposal and what's built of it.

This file wins where they differ.

---

## 1. Goal and working rules (agreed with the user)

- **Goal:** make the phone conversation as natural as possible. Judge every turn-taking choice by "what would a good human listener do". If unsure, ask.
- **Ask before changing anything the caller experiences** (interrupts, turn ends, what's ignored, voice, timing). Present options; don't decide.
- **`interruptSensitivity` is always `high`.** The caller must always be able to stop the agent. Never change it.
- **Latency only, never cost** in analysis or tracing.
- **The user runs the tests.** Don't run them; give the command: `python -m unittest discover -s tests -t .`
- **Don't read `.env`** or use the project's credentials (OpenAI, Twilio, Cloudflare, TypeSafe) to call external services unless the user explicitly asks for that specific action. Querying local Phoenix (localhost:6006) is fine.
- **No subagents or workflows** unless asked. Smallest action that answers the request. A pasted command or URL is not a request to run it.
- **Understand the whole call path** (and what ConversationRelay already provides natively) before designing a fix.
- **"Minimal change" means complete** (all agreed points), no extra code.

---

## 2. Running it

- Server: `python3 -m uvicorn src.main:app --reload --port 8000` (venv at `/Users/dnaidu/projects/.venv`, Python 3.14). Exposed through ngrok; `DOMAIN` in `.env` is the ngrok host. Twilio number's voice webhook → `https://<DOMAIN>/incoming-call`.
- Tracing: Arize Phoenix locally at http://localhost:6006, project `default`. `OTEL_EXPORTER_ENDPOINT=http://localhost:6006/v1/traces`.
- Test calls are made by the user from a UK mobile (+44…) to the Twilio number (+44 7575 583935). The DB patient for that phone is **Alice Jones**, with an appointment with **Austin James on 2026-12-01 10:00** (status booked, so the tool now reports it as `missed`). The second row is an identical duplicate (same provider and time); deleting it was suggested, not done.
- The decision client is created **once per server process**: changing `DECISION_PROVIDER` needs a server restart.

### Environment gotchas (all hit this project)
1. **Exported shell variables override `.env`** (pydantic-settings). The uvicorn terminal once had `DECISION_PROVIDER=clef`, `DECISION_URL`, `DECISION_API_KEY`, `DECISION_MODEL`, `DECISION_THRESHOLD` exported, so `.env` changes did nothing. Fix: `unset …` in that terminal, or a new tab. Check a running server's env (names only, hide keys): `ps eww -p <pid> | tr ' ' '\n' | grep -E '^(DECISION|JEV)_'`.
2. **Zscaler TLS inspection** intercepts `api.typesafe.ai` (Jev) but not Cloudflare or OpenAI. Needed:
   - `export SSL_CERT_FILE=~/.certs/ca-with-zscaler.pem` in the uvicorn terminal (certifi bundle + Zscaler root from the System keychain; already built at that path).
   - Python 3.13+ strict X.509 rejects Zscaler's intermediate ("Basic Constraints of CA cert not marked critical"). The decision client now clears `VERIFY_X509_STRICT` (`_tls_context()` in [client.py](../src/decision/client.py)). Planned replacement: the `truststore` package (OS trust store), which also removes the need for `SSL_CERT_FILE`.
   - Jev latency measured on this laptop includes Zscaler overhead; Clef's doesn't. For a fair comparison ask IT to exempt `api.typesafe.ai`, or test off-VPN.
3. **Security:** the user pasted a full Cloudflare API token in chat on 2026-12-02. Recommended revoking/rotating it. Don't repeat tokens in files or messages.

---

## 3. What the app is

A clinic appointment voice agent ("Atlas Healthcare") on **Twilio ConversationRelay** (Twilio does STT and TTS; we get text over a WebSocket) with **OpenAI gpt-4o** as the main model and an optional **decision model** (Clef-flash or Jev) feeding a per-call **turn controller**. FastAPI + NiceGUI UI (`/pages`), SQLite (`scheduling.db`). `project.md` (rewritten 2026-12-07) has the architecture diagram and directory map; `README.md` is the setup guide.

Branch `fast-and-slow`; last commit `bb3829e make it conversational` (2026-12-07 09:45). It has everything up to HOW YOU LISTEN / HONESTY, the cut-off note change and `HOLD_MS` 400.

**Uncommitted:** everything from 2026-12-07 after 09:45, in 10 modified files:
- HOW YOU TALK and the missed/reminder rules;
- the tool contract;
- the caller lookup at call start;
- the parallel decision model;
- the label descriptions;
- the main-model warm-up and keep-alive.

Also uncommitted, these untracked files:
- the docs in `docs/`;
- `project.md`;
- `tests/test_conversation_graph.py`;
- `scripts/replay_decisions.py`.

`.env` shows as untracked, so it isn't gitignored: don't `git add -A`.

### Call path
1. `POST /incoming-call` ([call_controller.py](../src/twilio/call_controller.py)) returns TwiML `<Connect><ConversationRelay …>` built by `_relay_attrs()` (shared with the reconnect branch of `/action` on error 64105). Greeting: "Hello. I am the scheduling assistant. How can I help you today?"
2. Twilio opens `wss://<DOMAIN>/ws` → `handle_relay_websocket` ([websocket_receiver.py](../src/twilio/websocket_receiver.py)). It sets up the call span, the session and the `TurnTimeline`. While the greeting plays, it starts three things in the background:
   - the decision-client warm-up;
   - the main-model warm-up (`llm_service.warm()`, one tiny gpt-4o request);
   - the caller lookup (`load_caller_context`: `lookup_patient` + `get_patient_appointments`, which fills `state.caller_context`).

   Then it creates the `TurnController`. `_run_agent_loop` routes `prompt`, `interrupt`, `info` and `dtmf` to the controller (interrupt: controller first, then timeline).
3. [turn_controller.py](../src/orchestration/turn_controller.py) applies rules T1–T16 (below). A fresh prompt starts a turn via `process_turn` at once. The decision model is asked from the turn's `first_output` hook, alongside the first LLM request. A prompt that arrives while a turn is running is decided first, then dropped, queued or merged.
4. [conversation_graph.py](../src/orchestration/conversation_graph.py) `_run_turn`:
   - adds the caller message, then runs up to 5 LLM rounds (tools in between);
   - on the first round, `_gate` holds the model's first output until `hooks.first_output()` returns. "restart" reruns the round (with the directive just set); "stop" ends the turn (hand-off).
   - streams text tokens straight to Twilio via `ConversationRelaySender.speak` ([relay_sender.py](../src/twilio/relay_sender.py)).

   Hooks from the controller: `first_output`, `directive`, `cut_off_note`, `tool_round_opener`, `gate_tool`, `round_starting`, `turn_finishing`, `max_rounds_reached`, `opener_last`. `_build_messages` builds the system prompt each round with `state.caller_context`.
5. [llm_service.py](../src/llm/llm_service.py): OpenAI streaming; yields `TextToken`, `ToolCallStart` (early, for the opener), `ToolCallEvent`; stops when the turn's `interrupted` event is set. The client keeps idle connections for 120 s; the httpx default of 5 s meant most turns opened a new connection.
6. [turn_timeline.py](../src/twilio/turn_timeline.py): turns all events into OpenTelemetry/OpenInference spans (`call`, `greeting`, `turn`, `caller speaking`, `agent speaking`, `silence · waiting for caller`, `tts · first audio`, `stt · end-of-speech`, `llm`, `tool: …`, `decision · …`).
7. `/action` (session end): enqueue to Flex if handoff data and `TWILIO_FLEX_WORKFLOW_SID`, else hang up; reconnect on 64105. `/status-callback` appends a system message.

Other parts (not involved in the turn work): `/ws-bridge` + `bridge_manager.py` (two-party translation), `/webhook` ([webhook_router.py](../src/webhook_router.py), Conversation Intelligence → Twilio Memory via `memory_client.py`), `/inbound-forward`, `/simple-call`, NiceGUI pages in `src/ui/`.

### Tools ([src/tools/](../src/tools/))
`lookup_patient` (by caller phone), `register_patient`, `get_patient_appointments` (booked appointments; a past one is reported as `missed`), `check_availability`, `schedule_appointment`, `reschedule_appointment`, `cancel_appointment`, `send_sms` (run after the agent finishes speaking), `switch_language` (en-US, es-US, fr-FR, de-DE; sends a `language` message).

### System prompt ([system_prompt.py](../src/llm/system_prompt.py))
The prompt is built in this order:
1. Scheduling guidelines: confirm before booking changes, SMS after changes, register unknown callers, plus two rules added 2026-12-07:
   - a missed appointment: say when it was, without blame, and offer to book a new one;
   - say honestly that the agent can't see whether reminders were sent.
2. HOW YOU TALK, HOW YOU LISTEN and HONESTY, from the framework's core prompt (2026-12-04 and 12-07).
3. WHAT YOU ALREADY KNOW ABOUT THE CALLER, from the call-start lookup. When it's there, "always call `lookup_patient` first" is left out.

Known problems:
- **Missing tool:** it still references an `escalate_to_human` tool that doesn't exist.
- **Rescheduling bias:** gpt-4o used to push rescheduling. On the 12-07 10:45 call it offered to book a new appointment instead.
- **Complaints:** it doesn't yet accept a complaint before answering. That needs the framework's complaints line, which isn't live.

---

## 4. Configuration ([config.py](../src/config.py), overridden by `.env`, overridden by shell)

What the user runs (from Twilio's call properties, 2026-12-03): STT `Deepgram` / `flux` (`flux-general-en`), speech timeout 3000, interrupt sensitivity high, interruptible, TTS **Google `en-US-Chirp3-HD-Aoede`** (from `.env`; the code default is an ElevenLabs voice ID), `DECISION_PROVIDER=jev`, `DECISION_DEADLINE_MS=250` (code default still 120).

| Setting | Default | Notes |
|---|---|---|
| `TTS_VOICE` / `TTS_LANGUAGE` | `lcMyyd2HUfFzxdCaC4Ta` / `en-US` | sent as `voice`, `language` |
| `TTS_PROVIDER` | `ElevenLabs` | **unused**: `ttsProvider` isn't sent since `_relay_attrs()` was introduced (see open items) |
| `TRANSCRIPTION_PROVIDER` / `SPEECHMODEL` / `TRANSCRIPTION_LANGUAGE` | `Deepgram` / `flux` / `en-US` | A provider/model mismatch ends the session with error 64101 |
| `TURN_DETECTION` | `false` | Twilio's semantic turn model; ignored with Flux; not HIPAA-eligible |
| `EOT_THRESHOLD`, `SPEECH_TIMEOUT` | unset | Flux tuning (0.5–0.9, default 0.8; ms, default 3000 with Flux) |
| `IGNORE_BACKCHANNEL` | `false` | keep false: "okay" must be able to stop the agent |
| `ECHO_PROMPT_FILTERING` | `true` | user chose to keep it |
| `interruptSensitivity` | always `high` | hard-coded, no setting |
| `DECISION_PROVIDER` | `none` | `none` \| `clef` \| `jev` |
| `DECISION_URL` / `DECISION_API_KEY` / `DECISION_MODEL` | — / — / `clef-flash` | Clef only. URL `https://api.cloudflare.com/client/v4/accounts/<ACCOUNT_ID>/ai/run/@cf/cloudflare/clef-flash`, Cloudflare API token with Workers AI permission |
| `JEV_URL` / `JEV_API_KEY` / `JEV_MODEL` | `https://api.typesafe.ai/v1/systemone` / — / `jev-latest` | Jev only; key from console.typesafe.ai/keys |
| `DECISION_DEADLINE_MS` / `DECISION_THRESHOLD` | 120 / 0.8 | shared by both providers. Since the parallel change (12-07) the deadline no longer delays the main model; raising it to ~800 ms was proposed, not done |
| `OPENER_LAST`, `HOLD_MS`, `INTERRUPT_RECOVERY_MS`, `SILENCE_MS`, `STILL_CHECKING_MS`, `KEYPAD_GAP_MS` | false, 400, 3000, 5000, 2500, 2500 | controller timers (`HOLD_MS` was 800 until 2026-12-04; also set in `.env.example`; check `.env` doesn't still say 800) |

**Pending config cleanup (user agreed in principle, not done):** declare settings in `config.py` with defaults = what's actually run; `.env` only for secrets and deliberate overrides; `.env.example` = secrets + commented optional overrides. Needs the user to state the values they run (I don't read `.env`) and to decide whether to send `ttsProvider` again (recommended: yes, and set `TTS_PROVIDER=Google` with the Chirp voice).

---

## 5. ConversationRelay facts (from Twilio docs and observed)

- **Turn end:** without Flux or `turnDetection`, Twilio sends the prompt at the first silence (splits sentences). Flux (`speechModel="flux"`) has its own end-of-turn model (`eotThreshold`, `speechTimeout` = max silence, default 3000 ms with Flux).
- **Interrupts:** `interruptSensitivity` high/medium/low; `ignoreBackchannel`; `interruptible` default `any`. Twilio's reported interrupt options: confidence threshold 0.7, `by-chars`, input length threshold 3.
- `reportInputDuringAgentSpeech` defaults to `none`: a prompt arrives during agent speech only if it also interrupts. `partialPromptOnHangup` default true. Settings can change mid-call with a `config` message (not used).
- `clientSpeaking` / `agentSpeaking` info events aren't documented. Observed: `clientSpeaking` on at first speech detection, off together with the prompt. With Flux these come from Flux's turn events.
- `tokensPlayed` info events report text as it plays; `interrupt` carries `utteranceUntilInterrupt` (what was heard) and `durationUntilInterruptMs`.
- **Observed (hypothesis, fits timing, unverified):** after an interrupt, Twilio discards agent text that arrives *while the caller is still speaking*; text sent after the caller's prompt plays.
- **Observed repeatedly:** the first words of speech that interrupts the agent are often missing from the prompt ("to. I'm really sorry about that.", "wanted to check…").
- Python TwiML: keyword names become attributes via lower camel case (`speech_model` → `speechModel`); `stt_speechModel` rendered as invalid `sttSpeechmodel` (was the reconnect bug).
- The app sends Twilio only `text` messages (plus `language`, `sendDigits`, `end` when used). Every non-text message is recorded as a `→ <type>` event on the current span.

---

## 6. Decision models

Both use the same wire format, implemented once in [client.py](../src/decision/client.py) (`HttpDecisionClient`; `build_client(provider, url, key, model, deadline_ms)`; span `decision · <model> (cloudflare|typesafe)`):

- Request: `{"model", "state": {...}, "questions": {id: {"type": "noul"|"choice"|"score", "instructions", "criteria"}}}`. Choice criteria = label→description (every label has a real description since 2026-12-07; before, `turn_need` and `response` sent the label as its own description); score criteria = levels lowest first; noul has no criteria.
- Response: `answers[id]` with `type` plus `noul` (P(yes)) | `choice` + `probabilities` + `confidence` | `score` + `confidence` (+ `legend`, `probabilities`). Cloudflare wraps it in `result`; TypeSafe doesn't (`body.get("result", body)` handles both). Jev also returns `model` (resolved version, e.g. `jev-1.14.0`), recorded as `decision.model_version`.
- Deadline (`DECISION_DEADLINE_MS`), request shielded and left to finish after the deadline so the keep-alive connection survives (httpx timeout 5 s, pool 20, keepalive 120 s). Cutoff: 3 consecutive failures/lates → disabled 30 s. `warm()` at call start (span `decision · warm-up`, result ignored, doesn't count toward the cutoff). `NullClient` for `none`.
- A late request that later fails logs a long asyncio "exception in shielded future" traceback. Harmless; a one-line-log fix was offered, not approved yet.

The four questions ([policy.py](../src/decision/policy.py), `HOT_PATH`), acted on only at p ≥ `DECISION_THRESHOLD`:
- `complete` (yes/no): "Has the caller finished…?" → T2 hold when confidently *not* finished.
- `turn_need` (choice): answer_now, lookup, availability, change_booking, clarify, human → T5.
- `response` (choice): answered, confirmed, declined, asked_something_else, backchannel, no_question_pending → T3, T14. (`unclear` removed 2026-12-04, replaced by `clarity`.)
- `clarity` (choice): clear, vague, misheard → T4, T14. ConversationRelay gives no transcription confidence, so this is the only check on noisy transcripts. Design: [voice-agent-framework.md](voice-agent-framework.md) §4.4.

### Measured so far
| | Clef-flash (Cloudflare) | Jev (TypeSafe, via Zscaler) |
|---|---|---|
| On time at 250 ms | ~40–60% of requests | 8 of 8 (2 calls) |
| Request time | 100–250 ms on time; late 264–860 ms | 160–196 ms |
| Warm-up (new TLS) | 444–841 ms | 552–604 ms |
| Confident answers (≥ 0.8) | rare (max ~0.78); almost never changed anything | frequent; of 3 that changed behaviour in the 17:20 call, 2 were wrong |

Jev's wrong confident answers:
- **2026-12-02 17:20:** `turn_need=lookup` 0.92 when the data was already in history (fixed by the opener change below); `complete=False` 0.90 on a finished sentence (800 ms hold, caller waited 2.55 s). One right: `complete=False` 0.93 on "…should I call back? Or", but the caller resumed after ~1 s, after the 800 ms hold had expired.
- **2026-12-04 17:39:** `complete=False` 0.91 on "…give me a call and let me know," (trailing comma); the caller didn't continue, so the 800 ms hold took the wait to 3.1 s.

Overall, 4 of 7 behaviour-changing confident answers so far were wrong, counting the 12-03 16:27 call (framework §2). These came before the label descriptions.

2026-12-07 calls:
- **Request times:** Jev answered in 120–200 ms every time.
- **No effect:** nothing was confident enough to change behaviour. The one confident correct answer (`response=asked_something_else`) feeds no rule.
- **10:45 call, first turn late:** the request went out 113 ms after the prompt, not 2–5 ms as on later turns, so the 250 ms deadline expired although Jev took 185 ms. The guess is a one-off ~110 ms block of the event loop by the first gpt-4o request after a server reload. The main-model warm-up was added for this; check the gap on the next call's first turn.

---

## 7. Turn-controller rules as they behave now

| # | Rule |
|---|---|
| T1 | Each final prompt → the main model starts at once and one decision request (deadline) runs alongside it, in the turn's `first_output` hook. The model's first output (text or tool call) waits for the answer (~150 ms vs ~1 s to first token, so normally no wait). Late/error → defaults. Outcome on the turn span: `decision.outcome` = answered \| late \| error \| cutoff \| off. A prompt arriving while a turn is running is decided before routing (T3/T8/T9), as before. |
| T2 | Confidently not finished → the model's first output is held `HOLD_MS` (400) while it keeps working; a prompt in that time merges (T8). A merged fragment isn't held again; an "okay" during the hold merges instead of being dropped. |
| T3 | "Okay"/backchannel while a turn is still working and nothing is cut off → dropped. After a cut-off it goes to the main model with the cut-off note; during a T2 hold it merges with the held fragment. |
| T4 | `clarity`=vague in a row → repair ladder: 2 readback, 3 two choices, 4 keypad, 5 hand off (directive appended after history). `clarity`=misheard → from the first one: 1 check the best guess / ask to repeat, 2 "noisy line" + keypad for numbers, 3+ offer a person. Misheard turns still go to the main model. Only a confident `clear` resets a streak. The directive is added by restarting the turn's first LLM round (the request already in flight doesn't have it). |
| T5 | `turn_need` lookup/availability/change_booking → an **acknowledgement** ("Got it." / "Alright." / "I see.") spoken as soon as the decision is in and added to history. It promises nothing. The main model's first request doesn't see it. "human" → the hand-off line is spoken and the model's reply is dropped. |
| T6 | Model starts a tool call before saying anything itself (T5 acknowledgement doesn't count) → opener of T5's kind ("Let me pull that up.", "Let me check the schedule." …) or a general one. |
| T7 | 2.5 s of dead air mid-turn → one "Still checking, thanks for waiting." Counted only while agent audio is off and no sent text is waiting to play: started at turn start and on `agentSpeaking` off, stopped by `agentSpeaking` on or new text (since 2026-12-04; before, it counted from the last text *sent*, so it fired while earlier audio was still playing and right before the answer). |
| T8 | New prompt while the running turn hasn't spoken or used a tool → cancel, merge texts, restart (the decision model is asked again about the merged text, alongside the main model). |
| T9 | New prompt while the running turn has spoken → queued; its decision answer is reused unless queued prompts merged. |
| T10 | Caller interrupts → history keeps only what was heard (`policy.heard_part`). The caller's next turn gets a **cut-off note** (heard / not heard, ending "Respond to what the caller says now. Repeat what they missed only if it still matters." since 2026-12-04), placed as a system message **directly before the caller's words** (so their words come last). If the cut-off audio belonged to an earlier round (the opener during a tool call), the answering round still speaks. |
| T11 | No prompt within 3 s of an interrupt → code replays the cut-off sentence: "Sorry, as I was saying. <sentence from its start>". |
| T12 | Agent audio finished → deferred work (SMS, hand-off, hang-up), then the silence timer. |
| T13 | 5 s caller silence → re-ask last question ("Sorry, I didn't catch that. …"), then nudge, then goodbye + end. |
| T14 | Book/reschedule/cancel refused until the decision model says `confirmed` (unknown = allowed); a confident `clarity`=misheard also refuses. |
| T15 | `send_sms` runs after the agent finishes speaking (or at hang-up). |
| T16 | Max rounds or hand-off → `end_session` with handoff data. |

Openers/acknowledgements are fixed phrases in [phrases.py](../src/decision/phrases.py); none is used twice in a call. Cut-off note wording: `CUT_OFF_NOTE` / `CUT_OFF_NOTE_NOTHING_HEARD`.

### Changes made in this work (all uncommitted, tests updated but run by the user)
1. Clef integration: wire format, deadline, background late requests, connection tracing, warm-up, cutoff.
2. Interrupt of the opener no longer stops the answer (`round_spoke`, `round_starting`, `_resume_after_cut_off`).
3. "Setting attribute on ended span" fixed (`turn_finishing` hook; controller before timeline on interrupt).
4. Queued prompt asks the decision model only once.
5. TwiML: Flux + echo filtering on new calls; shared `_relay_attrs()` for reconnects; sensitivity hard-coded high; `ignoreBackchannel` back to false.
6. Cut-off note (T10) and narrowed T3; then the note moved to **before** the caller's words (2026-12-02; verified in the 17:20 call: the agent answered the caller first, then continued).
7. Jev support alongside Clef (`DECISION_PROVIDER=none|clef|jev`), `ClefClient` renamed `HttpDecisionClient`, `decision.model_version`.
8. TLS strict-check workaround for Zscaler (temporary).
9. T5 lookup opener → acknowledgement; the lookup is announced only on an actual tool call (2026-12-03; not yet seen in a live call).
10. `clarity` question (clear / vague / misheard) with label descriptions; vague drives T4, misheard gets its own check ladder and blocks T14 (2026-12-04; not yet seen in a live call). Design and the rest of the framework proposal: [voice-agent-framework.md](voice-agent-framework.md).
11. T7 counts dead air only (2026-12-04; not yet seen in a live call). Known gap: if Twilio never plays text we sent (no `agentSpeaking` on), T7 stays off for the rest of that turn.
12. **2026-12-04: prompt and timing**
    - HOW YOU LISTEN and HONESTY added to the system prompt;
    - the cut-off note ends "Respond to what the caller says now. Repeat what they missed only if it still matters.";
    - `HOLD_MS` 800 → 400.

    Seen on the 12-07 09:40 call: the reminder complaint was answered.
13. **2026-12-07: prompt and data**
    - HOW YOU TALK added, replacing three old guideline lines;
    - domain rules for missed appointments and reminders;
    - `get_patient_appointments` reports a past booked appointment as `missed`.

    Seen on the 10:45 call.
14. **2026-12-07: caller context at call start** (framework §7a). `load_caller_context` runs both lookups while the greeting plays and puts a "WHAT YOU ALREADY KNOW ABOUT THE CALLER" block in the system prompt. Seen on the 10:45 call: the first answer took one round, heard 1.85 s after the caller stopped.
15. **2026-12-07: decision model in parallel** (T1, T2, T4, T5 above).
    - `TurnHooks.first_output` and `_gate` in conversation_graph; `_first_output` and `_apply_decision` in the controller;
    - the held-fragment state (`_held`, `_release_hold`) and the `preamble` parameter were removed.

    Seen on the 10:45 call. Hold, acknowledgement, directive and hand-off haven't fired live yet.
16. **2026-12-07: label descriptions** for every choice label of `turn_need` and `response`, plus a test.
17. **2026-12-07: `scripts/replay_decisions.py`** (framework O1/O2). Not run: it needs approval for TypeSafe calls.
18. **2026-12-07, after the 10:45 call: main-model warm-up** at call start and a **120 s keep-alive** on the OpenAI client. Not yet seen on a call.

---

## 8. Open issues and pending decisions

### Waiting on the user
1. **T2 hold + `complete` question:** user wants to test Jev's confidence with a non-Flux model before deciding whether to remove them.
   - **Evidence so far:** with Flux, every hold was wrong or too short to help.
   - **Since 12-07** the hold (400 ms) overlaps the main model's work, so a wrong hold now costs little.
2. **T11 replay:** keep the code replay, or run a model turn with the cut-off note (more natural, 1–2 s slower)?
3. **Whether a decision model stays in the hot path at all**, and Clef vs Jev (fair comparison needs Zscaler bypass).
4. **Config cleanup and `ttsProvider`** (section 4).
5. **Option B for TLS:** switch the decision client to `truststore`.
6. **One-line log for failed late decision requests.**
7. **Framework proposal** ([voice-agent-framework.md](voice-agent-framework.md), §11).
   - **Done 12-07:** the "don't say you're checking" rule (part of HOW YOU TALK) and caller context at call start (§7a).
   - **Still open:** the rest of the core prompt (including the complaints line), the question set (§4.2), the controller changes (§5), and the profile.
8. **Decision-model evaluation:**
   - run `scripts/replay_decisions.py` on past traces (TypeSafe calls; needs approval);
   - make one call with `DECISION_PROVIDER=none` and one with `jev` on the same script, and compare.
9. **Raise `DECISION_DEADLINE_MS`** to ~800 (costs nothing since the parallel change; would have saved the late first turn on the 12-07 10:45 call).
10. **Flux splitting one thought into several prompts** (12-07 10:45: pauses of 1.2–1.4 s gave three prompts). It worked out, but one reply was sent 0.47 s before the caller resumed. `EOT_THRESHOLD` / `SPEECH_TIMEOUT` would change this; it's a turn-taking change for the user to decide.
11. **Complaints line:** add "Complaints: acknowledge once, say plainly what you can and can't do, then offer the next step" from the core prompt (12-07 10:45: "isn't that what you should have done?" got the facts but no acknowledgement).
12. **Duplicate appointment row** in `scheduling.db`: delete one. Suggested, not done.
13. **Identity before details:** with the caller looked up at call start, the agent can mention the caller's appointments (or name) before they've said who they are (framework §7a open point).

### Investigating
- **2026-12-03 13:48 call (trace `f5c71d648b76240ec64d747425409a4b`, call `CA763f45618caeb0d60ba0035572a0fd0c`): Twilio stopped hearing the caller.** The caller spoke 12.6–25.8 s but only "I wanted to call because I had an appointment that I kinda missed." arrived (the apology was lost); from 33.2 s to hang-up at 44.3 s Twilio sent no speaker events, interrupt or prompt, so the agent couldn't be interrupted and T13 re-asked. Voice Insights: jitter ~0, packet loss 0 both ways, so not the network. Our app sent only text. Remaining suspects: Flux transcription stalling on Twilio's side, or the handset sending silence (mute/noise suppression). Next: Voice Insights call-summary tags (silence), Debugger for the call SID, then a Twilio support ticket with these timestamps; compare with a non-Flux model (e.g. Deepgram `nova-3`).
- **Caller continues talking right after a prompt (2026-12-02 16:47 call, trace `835d7a865c46ffc0eb387d2e6098136a`):** the opener was dropped by an empty interrupt, the answer kept streaming while the caller still spoke, Twilio appears to have discarded the part sent during their speech, so the caller heard "…1st at 10:00 AM. Would you like to reschedule", then a second near-duplicate question queued behind it. Proposed fix (not approved): while the caller is speaking after an interrupt, hold the agent's text; if a prompt arrives, cancel and merge (keep tool results); if speech stops without a prompt, send the held text. Needs verification that Twilio drops text during caller speech, and that `clientSpeaking` off is sent for false starts.
- **First words of barge-in speech lost** (section 5). Twilio/Flux side; can't be fixed from the prompt.
- **Merge race:** a prompt arriving during a turn waits for the decision model before the merge check, so the turn may start speaking first and the prompt gets queued instead of merged. Lower priority with Flux. Still true after the parallel change: only fresh prompts skip the wait.
- **First-turn event-loop block** (12-07 10:45): ~110 ms between "llm round started" and the `llm` span on the first turn, which made Jev late. The main-model warm-up should remove it. Check the next call's first turn.
- **OpenAI's own idle timeout** is unknown. If it closes connections before our 120 s keep-alive, those turns open a new connection as before (the SDK retries connection errors).

### Noticed, not touched
`policy.heard_part` finds the agent message inside `utteranceUntilInterrupt` by its first 20 characters, so if the utterance also holds earlier text (an opener) and the caller heard under 20 characters of the message, it returns "" and T10 drops those few heard words from history (low impact: the model repeats 2–3 words; a fix that matches the heard tail against the message start was offered, not approved);
`escalate_to_human` referenced but missing; `call.tools_used` doesn't include the call-start lookups (they aren't in the message history); an acknowledgement isn't in the main model's first request (possible "Got it. Sure, …"); controller-spoken lines (silence prompts, replays, hand-off) aren't tracked as `VoiceTurn`s; stale parts of `docs/turn-controller.md` (latency table, "Clef ~40 ms", T1 "120 ms", Status 2026-11-27); `.env.example` has a Google voice while the code default is ElevenLabs; does Flux support es/fr/de for `switch_language`? (unverified).

---

## 9. Call log (live tests)

| When (UTC) | Trace | Setup | Findings |
|---|---|---|---|
| 2026-12-02 14:30 | `e32e49be50710df494eae5ffac401043` | Clef, Flux | False `clientSpeaking` 180 ms after the opener → empty interrupt (possibly speakerphone echo); answer still played after fix 2; first prompt missing its start; T2 hold added 0.8 s; after "okay… go on" the agent didn't resume → cut-off note built |
| 2026-12-02 15:22 | `4ff86a18985aa3faa83db2d52378bcd2` | Clef, Flux | Cut-off note worked for "go ahead" but the agent ignored new content ("I wasn't sure I had to", "I didn't get a confirmation") → note moved before the caller's words. Clef late 4/7, nothing actionable. Caller wait 1.65–2.33 s |
| 2026-12-02 16:47 | `835d7a865c46ffc0eb387d2e6098136a` | Clef (shell override) | Caller kept talking after prompt; answer heard from mid-sentence; duplicate question (see section 8) |
| 2026-12-02 17:02, 17:06, 17:15 | — | Jev | TLS failures (Zscaler), then 401 (key), fixed by the user |
| 2026-12-02 17:20 | `209eb78cec70e04eace1fe489a0e59fd` | Jev, Flux | Jev 6/6 on time; note-before-words fix worked; false lookup opener → fixed; T2 hold on a finished sentence |
| 2026-12-03 13:48 | `f5c71d648b76240ec64d747425409a4b` | Jev, Flux, Google TTS | Twilio stopped hearing the caller (section 8); model asked for name instead of `lookup_patient` |
| 2026-12-03 16:27 | `edb2398c01d18b83f7b2d816ed5f4ab1` | Jev, Flux | Basis of the framework proposal (framework §2): raw data read out, long replies, reminder question unanswered, early close; caller hung up |
| 2026-12-04 17:39 | `d6399616eb384bf7ab92bfca415452d9` | Jev, Flux, hold 800 | "Why didn't you call me" lost its first words on barge-in; the cut-off note made the model repeat its unheard sentence instead of answering; a wrong hold (trailing comma) took the wait to 3.1 s → listen/honesty rules, note wording, hold 400 |
| 2026-12-07 09:40 | `e55583ec04a5a1cb08c8a58e549a49dd` | + listen/honesty, note, hold 400 | Complaint answered honestly but formally (10 s reply); missed appointment read as current; first answer 3 rounds (opener at 2.4 s). Hold and note didn't fire. Caller wait 1.57–2.44 s |
| 2026-12-07 10:45 | `2c61e6bdc4f774c8e144b29f0cb082dd` | + how-you-talk, missed/reminder rules, caller context, Jev in parallel, label descriptions | First answer in one round with "missed", heard 1.85 s after the caller stopped; reminder answer short and honest but didn't acknowledge the complaint; Flux split one thought into three prompts, unheard replies dropped cleanly; Jev late on turn 1 (~110 ms event-loop block). Caller wait 1.14–1.85 s |

Typical latency: main model first token 0.9–1.5 s (tool rounds ~0.8–1.1 s each), Twilio TTS first audio 0.5–1.0 s, caller wait (end of speech → first agent audio) 0.7–2.5 s.

---

## 10. Reading a call from Phoenix

Find the trace for a call that started after a given time, then dump the useful attributes:

```bash
curl -s "http://localhost:6006/v1/projects/default/spans?limit=300&start_time=2026-12-03T13:47:00Z" -o /tmp/recent.json
python3 -c "import json; d=json.load(open('/tmp/recent.json'))['data']; print({s['context']['trace_id'] for s in d if s['name']=='call'})"

curl -s "http://localhost:6006/v1/projects/default/spans?trace_id=<TRACE_ID>&limit=500" -o /tmp/t.json
python3 - <<'EOF'
import json
d = json.load(open('/tmp/t.json'))['data']; d.sort(key=lambda s: s['start_time'])
keep = ('decision.', 'controller.', 'turn.', 'latency.', 'prompt.raw', 'caller.', 'audio.cut', 'stt.')
for s in d:
    n = s['name']
    if n.startswith(('tool', 'stt', 'llm')): print('  --', s['start_time'][11:23], n); continue
    print('=====', s['start_time'][11:23], (s.get('end_time') or '')[11:23], n)
    def walk(p, v):
        if isinstance(v, dict):
            for k, x in v.items(): walk(f'{p}.{k}' if p else k, x)
        elif p.startswith(keep): print('   ', p, '=', str(v)[:300])
    walk('', s.get('attributes', {}))
    for e in s.get('events', []): print('    EV', e.get('timestamp', '')[11:23], e['name'], str(e.get('attributes') or '')[:220])
EOF
```

What the model was sent on a turn: the `llm` span's `input.value` (JSON with `messages`). The `call` span's events list every raw message from Twilio (`← prompt`, `← interrupt`, `← info.*`) and every non-text message we sent (`→ …`).

### Key attributes
- Turn: `turn.sent_text` (all text sent), `turn.heard` / `turn.heard_before_interrupt` (Twilio's `utteranceUntilInterrupt`), `turn.history_heard_only` (what history kept), `turn.interrupted`, `turn.end_reason`, `turn.overlapped*`, `turn.superseded_by`, `latency.caller_wait_ms` (end of caller speech → first agent audio), `latency.tts_ms`, `latency.llm_ms`.
- Controller: `controller.cut_off_note`, `controller.action` (hold / opener / handoff / dropped_backchannel / queued), event `llm round restarted with directive` (T4 since the parallel change), `controller.vague_streak`, `controller.misheard_streak`, `controller.repair_step` (readback / choices / keypad / misheard_check / misheard_noisy / misheard_offer_person). Calls before 2026-12-04 have `controller.unclear_streak` instead.
- Decision: `decision.outcome`, `decision.latency_ms`, `decision.<q>` and `decision.<q>_p` per question, `decision.available`; on the request span `decision.request_ms`, `decision.late`, `decision.over_deadline_ms`, `decision.connection` (new/reused), `decision.model_version`, markers `tcp connected`, `tls done`, `request sent`, `response headers received`, `response complete`.
- STT: `stt.caller_start_to_prompt_ms`, `stt.caller_started_during_agent_speech`, `stt.echo_match` / `stt.echo_overlap` / `stt.suspected_echo`.
- Call: `call.untranscribed_speech_count`, `call.longest_silence_ms`, `call.outcome`, `call.tools_used` (model-called tools only).
- Call-start lookups: `tool: lookup_patient` / `tool: get_patient_appointments` spans under the call span with `tool.at_call_start=true`. The main-model warm-up appears as an `llm` span at call start.
- Parallel decision check: on a turn, the `decision · …` span and the first `llm` span should both start within a few ms of `prompt received`.

---

## 11. Tests

The tests:
- **`tests/test_turn_controller.py`:** fakes for span, voice, timeline, sender, decider and graph. The fake graph calls `hooks.first_output()` like the real one, and `FakeDecider(release=…)` simulates a slow decision model. Covers rules T1–T16, including:
  - the model starting before the decision;
  - T2 hold and merge, and "okay" during a hold;
  - T9 decision reuse;
  - T10 opener interrupt and the cut-off note;
  - T3 after a cut-off;
  - the T5 acknowledgement plus tool opener.
- **`tests/test_conversation_graph.py`:** the first-output gate in `_run_turn`, with a faked LLM stream: output waits, "restart" reruns with the directive, "stop" drops the answer.
- **`tests/test_policy.py`:** decide, ladders, text helpers including `unheard_part`, and every choice label having a description.

The 12-07 test changes haven't been reported as run yet. Standard library only. There's no test for where the cut-off note lands in the messages sent to OpenAI (the fakes bypass `_build_messages`).
