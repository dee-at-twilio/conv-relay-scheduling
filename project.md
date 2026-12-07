Project summary

Last updated 2026-12-07 to match the code. How the agent is made conversational, and why: [docs/conversational-voice-agent.md](docs/conversational-voice-agent.md). Working notes, configuration and the call log: [docs/debugging-handoff.md](docs/debugging-handoff.md).

Our scheduling agent sits behind a Twilio phone number. When a patient calls, Twilio routes the call through Programmable Voice to Conversation Relay, which does speech-to-text and text-to-speech and sends the dialogue to our server over a WebSocket. A per-call turn controller decides who speaks and when; gpt-4o understands the caller, calls tools (patient lookup, availability, booking, SMS) and words the replies; an optional fast decision model answers typed questions about each caller message. The agent hands off to a human (Flex) when needed.

The flow looks like this:
1. Patient calls the Twilio number; `/incoming-call` returns `<Connect><ConversationRelay>` TwiML
2. Conversation Relay opens a WebSocket to `/ws` and plays the welcome greeting
3. While the greeting plays, the server looks up the caller and warms up the model connections
4. Each final caller utterance arrives as a `prompt`; the turn controller runs a turn: gpt-4o (with tools) and, alongside it, the decision model
5. Reply tokens stream back to Conversation Relay, which speaks them; interrupts, speaker events and played text come back as events
6. When the session ends, `/action` hangs up, enqueues to Flex (hand-off) or reconnects (error 64105)

Key design decisions
1. HTTP framework: FastAPI
2. UI: NiceGUI on the same FastAPI instance, under `/pages`
3. LLM: OpenAI gpt-4o, streaming with tool calls
4. Appointment data: SQLite (`scheduling.db`)
5. Turn-taking: a code state machine (the turn controller, rules T1–T16), not the LLM ([docs/turn-controller.md](docs/turn-controller.md))
6. Decision model: optional fast classifier (Jev or Clef-flash), run alongside the main model, never the only trigger for consequences
7. Flex handoff: session end with handoff data → action callback → `<Enqueue>` TwiML
8. Tracing: OpenTelemetry / OpenInference spans per call, turn, model request, tool and audio segment (Arize Phoenix locally)

Architecture

┌──────────────────────────────────────────────────────────────────────┐
│                        PATIENT (PSTN Phone Call)                     │
└────────────────────────────────┬─────────────────────────────────────┘
                                 │
┌────────────────────────────────▼─────────────────────────────────────┐
│ TWILIO: Programmable Voice · Conversation Relay (Deepgram Flux STT,  │
│ TTS, interruption) · TaskRouter / Flex                               │
└──────────┬──────────────────────────────────────┬────────────────────┘
           │ HTTP: /incoming-call, /action,       │ WebSocket /ws
           │ /status-callback                     │ prompt · interrupt · info · dtmf ⇅ text · language · end
┌──────────▼──────────────────────────────────────▼────────────────────┐
│ FASTAPI APP (src/main.py)                                            │
│                                                                      │
│  twilio/call_controller.py   TwiML for new calls and reconnects,     │
│                              action callback (hang up / Flex /       │
│                              reconnect), status callback             │
│  twilio/websocket_receiver   call span, session, timeline; call-start│
│                              lookup and warm-ups; routes events      │
│  orchestration/turn_controller   who speaks and when (T1–T16)        │
│      ├─ decision/client, policy, phrases   decision model, rules,    │
│      │                                     fixed phrases             │
│      └─ orchestration/conversation_graph   one turn: LLM rounds,     │
│                                            tools, first-output gate  │
│  llm/llm_service, system_prompt   gpt-4o streaming; the prompt       │
│  tools/*                          scheduling tools → db/*            │
│  twilio/relay_sender              messages to Conversation Relay     │
│  twilio/turn_timeline, telemetry  tracing                            │
│  session/session_manager          sessions by callSid                │
│  events/event_bus                 pub/sub → ui/* (NiceGUI)           │
│                                                                      │
│  Also: /ws-bridge (two-party translation, twilio/bridge_manager,     │
│  llm/translate), /webhook (Conversation Intelligence → Twilio Memory,│
│  webhook_router, intelligence/mapper, memory/memory_client),         │
│  /inbound-forward and /simple-call (plain forwarding)                │
└──────────────────────────────────────────────────────────────────────┘

Data flow: one call turn

Patient speaks
     │
     ▼
Conversation Relay (Flux decides the turn has ended) → {"type":"prompt","voicePrompt":"..."} over /ws
     │
     ▼
websocket_receiver → TurnController.on_prompt()
     │
     ├── a turn is already running → ask the decision model, then drop ("okay"), queue, or cancel and merge
     │
     └── otherwise → start the turn now: conversation_graph.process_turn()
              │
              ├── first LLM request sent; the decision model is asked at the same time (TurnHooks.first_output)
              │      decision in → hand off / hold (T2) / acknowledgement (T5) / restart with a directive (T4)
              │      the model's first output is released only after this
              │
              ├── text token → ConversationRelaySender.speak(token, last=False)  (+ EventBus → UI)
              ├── tool call starts → opener if nothing said yet (T6) → tool runs (booking tools checked by T14,
              │   SMS deferred until the agent finishes speaking, T15) → next LLM round
              └── final → speak("", last=True)
     │
     ▼
Conversation Relay speaks; info events (agentSpeaking, tokensPlayed) and interrupts come back
     │
     ├── interrupt → history keeps only what was heard; next turn gets a cut-off note (T10)
     ├── agent audio finished → deferred work (SMS, hand-off, hang-up), silence timer (T12, T13)
     └── hand-off → end_session(handoff_data) → POST /action → <Enqueue workflowSid="..."> → Flex agent

Directory structure

src/
├── main.py                        # FastAPI app, routers, /ws and /ws-bridge, NiceGUI mount at /pages
├── config.py                      # AppConfig (Pydantic Settings, reads .env)
├── telemetry.py                   # OpenTelemetry setup, LLM span helpers
├── webhook_router.py              # /webhook: Conversation Intelligence results → Twilio Memory
├── models/                        # session, patient/appointment, tool result, relay messages
├── db/                            # SQLite: database, patient/appointment repositories, webhook log
├── decision/
│   ├── client.py                  # DecisionClient: HttpDecisionClient (Jev / Clef), NullClient
│   ├── policy.py                  # questions, thresholds, ladders, text helpers
│   └── phrases.py                 # everything the controller says or instructs
├── orchestration/
│   ├── turn_controller.py         # rules T1–T16
│   └── conversation_graph.py      # process_turn, first-output gate, caller lookup at call start
├── llm/
│   ├── llm_service.py             # OpenAI streaming, warm-up, keep-alive
│   ├── system_prompt.py           # the system prompt
│   └── translate.py               # used by the bridge
├── tools/                         # base + registry; lookup_patient, register_patient, get_patient_appointments,
│                                  # check_availability, schedule/reschedule/cancel_appointment, send_sms, switch_language
├── twilio/
│   ├── call_controller.py         # /incoming-call, /action, /status-callback, /inbound-forward, /simple-call
│   ├── websocket_receiver.py      # relay WebSocket loop
│   ├── relay_sender.py            # messages to Conversation Relay
│   ├── turn_timeline.py           # spans for turns, audio, silences
│   └── bridge_manager.py          # two-party translation bridge
├── session/session_manager.py     # sessions and senders by callSid
├── events/                        # event bus and event types
├── intelligence/mapper.py         # Conversation Intelligence → memory writes
├── memory/memory_client.py        # Twilio Memory client
└── ui/                            # pages: dashboard, live calls, appointments; call_log keeps each call's events for the live page
tests/                             # turn controller, conversation graph (gate), policy
scripts/replay_decisions.py        # replay past turns through the decision model

ConversationRelaySender: 5 methods
Method	WS message sent	When used
1. speak(token, last, ...)	{"type":"text",...}	Stream reply tokens and controller phrases
2. play_media(source, ...)	{"type":"play",...}	Play audio (not used by the agent today)
3. send_digits(digits)	{"type":"sendDigits",...}	Send DTMF tones (not used by the agent today)
4. switch_language(tts_language, transcription_language)	{"type":"language",...}	switch_language tool
5. end_session(handoff_data)	{"type":"end",...}	Hang up, or hand off to Flex
