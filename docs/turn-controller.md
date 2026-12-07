# Turn controller

Last updated 2026-12-07. The architecture overview (for readers new to the project) is [conversational-voice-agent.md](conversational-voice-agent.md); day-to-day debugging is in [debugging-handoff.md](debugging-handoff.md).

## What it does

A per-call **turn controller** decides who speaks and when. The roles are split three ways:

- **Code** makes every decision: the rules below, timers, and counters.
- **The decision model** (Jev on TypeSafe, or Clef-flash on Cloudflare) only answers four typed questions about each caller prompt. It is optional.
- **The main LLM** (gpt-4o) only understands the caller and words the reply.

One turn runs at a time, and each turn has its own interrupt flag.

## Design decisions

| Decision | Why |
|---|---|
| **Code is the turn controller.** The decision model is only a sensor. | Controlling turns needs a clock, state across events, cancellation, counters and ordering. A model that scores one input at a time can't hold any of that, and its probabilities still need code thresholds. |
| **No fast-talker LLM.** Openers and acknowledgements are fixed phrases chosen by code; the main model writes every reply. | A fast and a slow model were tried on every turn, with the controller choosing which response to send (whichever came first). It didn't help latency, and the two generators repeated each other on a turn ("Sure, let me check" followed by "Sure! Let me check that for you"). Templates can't state facts, the controller knows exactly what was said, and every phrase is added to history. |
| **The decision model runs alongside the main model** (since 2026-12-07). Only the main model's first output (text or tool call) waits for the answer. | Running it first cost every turn ~150 ms and its answers rarely changed anything. Jev answers in ~150 ms and gpt-4o's first token takes ~1 s, so the wait is normally zero. Answers that need the first request changed (a repair directive) restart that round, so only those turns pay. |
| **A prompt arriving while a turn is running still waits for the decision** before routing (T3/T8/T9). | The agent holds the floor then, so the caller isn't waiting on it, and T3 needs the answer to drop an "okay". |
| **Separate streaks for vague and misheard answers**, rather than per-item tracking. | A confident "clear" resets them, so they act per question without the LLM tagging which item it asked about. Escalation uses the streaks, the silence count and the "human" intent, so there's no frustration score. |
| **Repair strategy is chosen by code and worded by the LLM.** | Code picks the strategy and the LLM only words it, so it can't loop. |

**Rejected alternatives**
- **Fast and slow models on every turn, controller sends whichever comes first** (tried): no latency gain, and the two generators repeated each other (see "No fast-talker LLM" above).
- **An LLM router before speaking:** adds a model call to every turn, with routing errors that can't be reproduced.
- **Fast model as the only voice:** a small model reading back dates and times is the riskiest content.
- **Speech-to-speech realtime:** a re-platform, losing ConversationRelay, the voice and STT choices, and the turn tracing. Revisit only if latency targets are missed.

**Latency.** Measured figures are in [debugging-handoff.md](debugging-handoff.md) §6 and §9. In short: Jev 120–200 ms per request; gpt-4o first token 0.8–1.5 s; caller wait 1.1–1.9 s on the latest calls.

## Rules

| # | Situation | What happens |
|---|---|---|
| T1 | Final prompt arrives | The main model starts at once. One decision-model request (4 questions, deadline `DECISION_DEADLINE_MS`) runs alongside it, from `TurnHooks.first_output`. The model's first output is held until the answer is in. A late or failed answer falls back to defaults. |
| T2 | Utterance looks incomplete | The model's first output is held for `HOLD_MS` (400) while the model keeps working. A new prompt in that time cancels and merges (T8). A merged fragment isn't held again. |
| T3 | "Okay" / "mm-hm" while a turn is still working on its answer | Dropped. Not dropped after a cut-off (it goes to the main model with the cut-off note, T10) or during a T2 hold (it continues the fragment). |
| T4 | Vague answers in a row | Repair ladder: read back → two choices → keypad → hand off. Misheard transcript: check the best guess → noisy line, ask again → offer a person. The directive is added by restarting the turn's first LLM round; the turn always reaches the main model. |
| T5 | Turn needs a lookup or booking change | An acknowledgement ("Got it.") is spoken as soon as the decision is in and added to history. It promises nothing, because the model may answer from what it already knows. "Human" → the hand-off line is spoken and the model's reply is dropped. |
| T6 | Model starts a tool call before saying anything itself (an acknowledgement doesn't count) | Opener that says a lookup is happening, of the kind T5 gave ("Let me check the schedule."), or a general one |
| T7 | 2.5 s of dead air mid-turn (agent audio off and nothing sent waiting to play) | One "still checking" line |
| T8 | New prompt; running turn hasn't spoken or used a tool | Cancel it, merge the texts, restart (the decision model is asked again about the merged text) |
| T9 | New prompt; running turn already committed | Queued, merged, run after the current turn. The decision-model answer is reused, unless two queued prompts were merged. |
| T10 | Caller interrupts | History keeps only what the caller heard. On the caller's next turn only, the main model gets a note of what they heard and what they didn't, ending "Respond to what the caller says now. Repeat what they missed only if it still matters." The note sits just before the caller's words. If the cut-off audio came from an earlier round of the turn (an opener or acknowledgement), the round that gives the answer still speaks. |
| T11 | No prompt within 3 s of an interrupt | Replay the cut-off sentence from its start |
| T12 | Agent audio finishes | Run deferred work (SMS, hand-off, hang-up) and start the silence timer |
| T13 | 5 s of caller silence | Re-ask the last question, then nudge, then say goodbye and end the call |
| T14 | Book, reschedule or cancel tool called | Refused when the decision model says the caller didn't confirm, or that the transcript looks misheard. Unknown → allowed. |
| T15 | `send_sms` called | Sent after the agent finishes speaking, or at hang-up |
| T16 | Max LLM rounds, or a hand-off | `end_session` with handoff data, after the hand-off line has played. The `/action` route enqueues to Flex if `TWILIO_FLEX_WORKFLOW_SID` is set; otherwise it hangs up. |

Openers and acknowledgements are fixed phrases that state no facts, and none is used twice in a call.

## Files

- [src/orchestration/turn_controller.py](../src/orchestration/turn_controller.py): the state machine (all rules above). `_first_output` applies the decision (hand-off, hold, acknowledgement, directive); `_apply_decision` updates the streaks and confirmation state.
- [src/orchestration/conversation_graph.py](../src/orchestration/conversation_graph.py): `process_turn` / `_run_turn` take `hooks`: `first_output` (T1 gate; `_gate` holds the first output and handles "restart" / "stop"), `tool_round_opener` (T6), `round_starting`, `turn_finishing`, `gate_tool` (T14/T15), `max_rounds_reached` (T16), `directive`, `cut_off_note`. Also `load_caller_context` (caller lookup at call start).
- [src/decision/client.py](../src/decision/client.py): `DecisionClient` interface, `HttpDecisionClient` (Clef or Jev; deadline, circuit breaker, warm-up) and `NullClient`
- [src/decision/policy.py](../src/decision/policy.py): the four questions, with a description for every choice label, and the pure rules (thresholds, ladders, heard-text helpers)
- [src/decision/phrases.py](../src/decision/phrases.py): everything said or instructed without the LLM
- [src/llm/llm_service.py](../src/llm/llm_service.py): streaming; yields `ToolCallStart` as soon as a tool call begins; `warm()` at call start; 120 s keep-alive
- [src/twilio/websocket_receiver.py](../src/twilio/websocket_receiver.py): routes relay events to the controller; starts the decision-model and main-model warm-ups and the caller lookup at call start
- Tests: [test_turn_controller.py](../tests/test_turn_controller.py), [test_conversation_graph.py](../tests/test_conversation_graph.py) (the first-output gate), [test_policy.py](../tests/test_policy.py)

## Configuration (`.env`)

| Setting | Default | Notes |
|---|---|---|
| `DECISION_PROVIDER` | `none` | `clef` (also set `DECISION_URL` and `DECISION_API_KEY`) or `jev` (also set `JEV_API_KEY`) |
| `DECISION_MODEL` | `clef-flash` | Clef only |
| `JEV_URL` / `JEV_MODEL` | `https://api.typesafe.ai/v1/systemone` / `jev-latest` | Jev only. Same request and response format as Clef. |
| `DECISION_DEADLINE_MS` | 120 (250 in the tested setup) | Counted from when the request is made. Now off the critical path, so it could be raised to ~800 ms at no cost (proposed, not done) |
| `DECISION_THRESHOLD` | 0.8 | |
| `OPENER_LAST` | `false` | `true` plays the opener as its own utterance; `false` lets the reply flow on from it |
| `HOLD_MS` | 400 | T2 (was 800 until 2026-12-04) |
| `INTERRUPT_RECOVERY_MS` | 3000 | |
| `SILENCE_MS` | 5000 | |
| `STILL_CHECKING_MS` | 2500 | |
| `KEYPAD_GAP_MS` | 2500 | |
| `TRANSCRIPTION_PROVIDER` / `SPEECHMODEL` | `Deepgram` / `flux` | Flux decides when the caller has finished |
| `TURN_DETECTION` | `false` | Twilio's turn model, for non-Flux speech models. Twilio ignores it with Flux. Not HIPAA-eligible. |
| `EOT_THRESHOLD` | unset (Twilio: 0.8) | How sure Flux must be that the caller finished. Higher means fewer split turns but a slower reply. |
| `SPEECH_TIMEOUT` | unset (Twilio: 3000 with Flux) | The longest silence before the turn ends anyway |
| `IGNORE_BACKCHANNEL` | `false` | Keep false: "okay" must be able to stop the agent |
| `ECHO_PROMPT_FILTERING` | `true` | The agent's own voice picked up by the caller's mic isn't transcribed |

`interruptSensitivity` is always `high`, with no setting: the caller must always be able to stop the agent by talking.

## Behaviour notes

- **With `DECISION_PROVIDER=none`,** the timer and ordering rules (T6–T13, T15, T16) still work. Holds, dropping "okay", acknowledgements, the repair ladders and the confirmation check stay inactive. The prompt must carry correct behaviour on its own.
- **When the decision model gives no confident answer, T14 lets the booking through** rather than blocking it. Blocking would loop forever with no decision model. The confirmation rule in the system prompt still applies.
- **An acknowledgement isn't in the main model's first request.** It's spoken while that request is in flight, so the model's reply can occasionally start with its own "Sure…" after "Got it." A restarted round does see it.
- **An acknowledgement counts as committed for T8:** a prompt arriving after it is queued (T9), not merged. Same as before the parallel change.

## Status (2026-12-07)

- On branch `fast-and-slow`. Committed up to `bb3829e` (2026-12-07 09:45, the controller before the parallel change). The parallel decision model and everything else from 12-07 after 09:45 are uncommitted.
- Live calls with Jev since 2026-12-02. The parallel decision model, label descriptions and the caller lookup at call start ran on the 2026-12-07 10:45 call. No hold, acknowledgement, directive or hand-off fired on it, so those paths are still untried live. The main-model warm-up and 120 s keep-alive were added after that call and haven't run on a call yet.
- Tests are updated for the parallel design. The user runs them: `python -m unittest discover -s tests -t .`

## Known limitations

- **Controller lines outside a turn aren't tracked as turns.** Silence prompts and replays don't get a `VoiceTurn` in the timeline. They appear only as `controller spoke` events, and interrupts of them are ignored. (Acknowledgements, "still checking" and the hand-off line are spoken inside a turn and are tracked.)
- **A merge can delete other history.** T8 deletes everything added to history after the cancelled turn started. A status-callback system message arriving in that window would be lost too.
- **Heard-text matching is a heuristic.** T10 matches the first 20 characters of the agent message against `utteranceUntilInterrupt`.
- **If Twilio never plays text we sent** (no `agentSpeaking` on), T7 stays off for the rest of that turn.
- **The keypad path (repair step 4, silence nudge) hasn't been tried on a live call.**
- **Hand-off without a Flex target just hangs up.**
