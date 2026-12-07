# Plan: Extend twilio-voice-conversation-relay Skill

Status: plan, not started. Sources updated to the current code on 2026-12-07 (by function, since line numbers move). The turn-taking patterns from the turn controller ([turn-controller.md](turn-controller.md)) aren't listed here yet.

## Context

The existing `twilio-voice-conversation-relay` skill covers the basics well (TwiML setup, WebSocket message types, streaming, voice config, limitations). This project's implementation adds several **production patterns not in the skill**. Rather than creating a duplicate skill, the plan is to contribute additions — either as a PR to https://github.com/twilio/ai or as a local extension skill.

## What the existing skill already covers (don't repeat)
- TwiML `<Connect><ConversationRelay>` setup (Python Flask + Node.js Express)
- WebSocket message types (prompt, interrupt, dtmf, error, text, end)
- Token streaming with `last: true`
- Voice/language/provider configuration
- 14 hard limitations (CANNOT section)

## What this codebase adds that is NOT in the skill

### 1. Action Callback — Reconnect + Flex Handoff
Source: `action_callback` and `_relay_attrs` in [src/twilio/call_controller.py](../src/twilio/call_controller.py)
- `action=` URL on `<Connect>` receives session-end events
- Error code 64105 = WS dropped unexpectedly → reconnect by returning fresh `<Connect><ConversationRelay>`, built from the same `_relay_attrs()` as new calls so a reconnect sounds and listens the same
- `HandoffData` JSON in the action POST → `response.enqueue(workflow_sid=...)` to Flex
- Fallback: `response.hangup()`

### 2. Status Callback → Live Session Injection
Source: `status_callback` in [src/twilio/call_controller.py](../src/twilio/call_controller.py)
- Twilio posts call status updates (ringing, in-progress, completed) to `/status-callback`
- Pattern: look up active session by `CallSid`, append status payload as a `role=system` message so the LLM sees call events in context

### 3. Interrupt Handling with asyncio
Source: `on_interrupt`, `_apply_heard` and `_take_cut_off_note` in [src/orchestration/turn_controller.py](../src/orchestration/turn_controller.py); `stream_completion` in [src/llm/llm_service.py](../src/llm/llm_service.py)
- One turn runs at a time, each with its own `interrupted = asyncio.Event()` (no shared flag on the connection)
- On `InterruptMessage`: set the running turn's event; the LLM stream stops at the next text token
- History keeps only what the caller heard (`utteranceUntilInterrupt`), and the caller's next turn gets a note of what was cut off
- An interrupt of an opener while a tool runs doesn't stop the answer still to come

### 4. Sender Abstraction
Source: [src/twilio/relay_sender.py](../src/twilio/relay_sender.py)
- Wrap the raw WebSocket in a typed class (`ConversationRelaySender`)
- Methods: `speak(token, last, lang, interruptible, preemptible)`, `play_media()`, `send_digits()`, `switch_language()`, `end_session(handoff_data)`
- Keeps message serialization out of business logic

### 5. Session Management Pattern
Source: `_run_agent_loop` in [src/twilio/websocket_receiver.py](../src/twilio/websocket_receiver.py)
- `init_session(call_sid, from_number, to_number)` on `SetupMessage`
- `register_sender(call_sid, sender)` so HTTP routes (status-callback) can reach the live WebSocket
- `end_session(call_sid)` in `finally` to guarantee cleanup even on disconnect

## Output: what to create

A new section **"Production Patterns"** to add to the existing skill (or a standalone `twilio-voice-conversation-relay-advanced` skill if contributing upstream isn't the goal).

File to create: `~/.claude/skills/twilio-voice-conversation-relay-advanced/SKILL.md`

Structure:
```
---
name: twilio-voice-conversation-relay-advanced
description: >
  Production patterns for ConversationRelay: action callback reconnect,
  Flex handoff via HandoffData, status callback injection into live sessions,
  asyncio interrupt handling, sender abstraction, and session management.
  Use alongside twilio-voice-conversation-relay for the basics.
---

## Prerequisites
(reference the base skill)

## Patterns

### 1. Action Callback: Reconnect + Flex Handoff
### 2. Status Callback → LLM Context Injection  
### 3. Interrupt Handling with asyncio
### 4. Sender Abstraction Class
### 5. Session Management

## CANNOT / Gotchas
(any new limitations discovered)

## Next Steps
```

## Critical files
- [src/twilio/call_controller.py](../src/twilio/call_controller.py)
- [src/twilio/relay_sender.py](../src/twilio/relay_sender.py)
- [src/twilio/websocket_receiver.py](../src/twilio/websocket_receiver.py)
- [src/orchestration/turn_controller.py](../src/orchestration/turn_controller.py)

## Verification
1. Invoke the skill in a new conversation and confirm all 5 patterns load
2. Check code examples compile (no syntax errors)
3. Optionally: open a PR to https://github.com/twilio/ai adding these patterns to the base skill
