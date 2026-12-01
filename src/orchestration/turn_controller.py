"""
Per-call turn controller: decides who speaks and when.

Code makes every decision. The decision model (src/decision) only answers typed questions about the
caller's words, and the main LLM (conversation_graph) only understands and words replies. Rules:

  T1  final prompt → one decision-model request with a hard deadline
  T2  utterance looks incomplete → hold briefly and merge with the next prompt
  T3  backchannel ("okay", "mm-hm") while the agent holds the floor → drop it; if the agent was cut off, replay
  T4  unclear answer → repair ladder: read back → two choices → keypad → hand off
  T5  turn needs a lookup or booking change → opener before the main model starts; "human" → hand off
  T6  model starts a tool call before saying anything → opener (graph calls TurnHooks.tool_round_opener)
  T7  no audio for a while mid-turn → one "still checking" line
  T8  new prompt while the running turn hasn't spoken or used a tool → cancel it, merge, restart
  T9  new prompt while the running turn has committed → queue it, run it after
  T10 interrupt → history keeps only what the caller heard
  T11 no prompt within the recovery window after an interrupt → replay the cut-off sentence
  T12 agent audio finished → run after-speaking work (SMS, hand-off, hang-up), start the silence timer
  T13 silence → re-ask, nudge, then say goodbye and end the call
  T14 booking tools are refused until the caller has confirmed
  T15 send_sms runs after the agent finishes speaking
  T16 max rounds / hand-off → end the session with handoff data (call_controller enqueues to Flex)

Without a decision model (NullClient) every T1-dependent rule uses its default; the timer rules still apply.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from opentelemetry import trace

from src.decision import phrases, policy
from src.decision.client import DecisionClient
from src.events.event_bus import event_bus
from src.events.event_types import TranscriptEvent
from src.models.session import ConversationMessage, SessionState
from src.models.tools import ToolResult

logger = logging.getLogger(__name__)

_TOOL_CALLS_PREFIX = '{"tool_calls":'


@dataclass(frozen=True)
class ControllerSettings:
    threshold: float = 0.8            # minimum calibrated probability to act on an answer
    opener_last: bool = False         # True: opener is its own utterance; False: the reply flows on from it
    hold_s: float = 0.8               # T2
    interrupt_recovery_s: float = 3.0  # T11
    silence_s: float = 5.0            # T13
    still_checking_s: float = 2.5     # T7
    keypad_gap_s: float = 2.5         # digits are submitted on "#" or after this pause


@dataclass
class _Turn:
    text: str
    voice: Any              # VoiceTurn (trace span + playback accounting)
    history_start: int
    interrupted: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    committed: bool = False  # has spoken or started a tool: can no longer be cancelled and merged
    opener_used: bool = False
    still_checked: bool = False
    heard: str | None = None  # set by an interrupt (T10)
    heard_applied: bool = False


def _is_on(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("on", "true", "start", "started", "1")


class _TurnSender:
    """What a turn speaks through, so the controller sees every word it sends."""

    def __init__(self, controller: TurnController, turn: _Turn):
        self._c, self._turn = controller, turn

    async def speak(self, token: str, last: bool = False, **kwargs: Any) -> None:
        await self._c._sender.speak(token, last=last, **kwargs)
        if token:
            self._c._turn_spoke(self._turn)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._c._sender, name)


class _Hooks:
    """conversation_graph.TurnHooks for one controlled turn."""

    def __init__(self, controller: TurnController, turn: _Turn, directive: str | None):
        self._c, self._turn = controller, turn
        self.directive = directive
        self.opener_last = controller._s.opener_last

    def tool_round_opener(self) -> str | None:  # T6
        return self._c._opener(self._turn, "tool")

    async def gate_tool(self, name: str, args: dict) -> ToolResult | None:
        return self._c._gate_tool(self._turn, name, args)

    def max_rounds_reached(self) -> str:  # T16
        self._c._after_speaking.append(lambda: self._c._end_session({"reason": "max_rounds"}))
        return phrases.HANDOFF


class TurnController:
    def __init__(
        self,
        state: SessionState,
        sender: Any,
        timeline: Any,
        decider: DecisionClient,
        run_turn: Callable[..., Awaitable[None]],
        run_tool: Callable[[str, dict, SessionState], Awaitable[ToolResult]],
        settings: ControllerSettings = ControllerSettings(),
    ):
        self._state = state
        self._sender = sender
        self._timeline = timeline
        self._decider = decider
        self._run_turn = run_turn
        self._run_tool = run_tool
        self._s = settings
        self._lock = asyncio.Lock()  # prompts are routed one at a time; relay events never wait on it
        self._active: _Turn | None = None
        self._last: _Turn | None = None  # most recent turn that spoke (interrupt target once it's done)
        self._held: tuple[str, Any, policy.TurnDecision] | None = None
        self._queued: tuple[str, Any] | None = None
        self._pending_prompts = 0
        self._cut_off: tuple[str, str] | None = None  # (agent message, part heard) awaiting replay
        self._after_speaking: list[Callable[[], Awaitable[Any]]] = []
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task] = set()
        self._after_tasks: set[asyncio.Task] = set()  # after-speaking work: awaited, never cancelled, at hang-up
        self._used_phrases: set[str] = set()
        self._agent_speaking = False
        self._caller_speaking = False
        self._unclear_streak = 0
        self._silence_count = 0
        self._caller_confirmed: bool | None = None
        self._digits: list[str] = []
        self._ended = False

    # ── relay events (called from the receive loop; never block) ────────────

    def on_prompt(self, text: str, lang: str | None = None, last: bool = True, raw: str | None = None) -> None:
        voice = self._timeline.start_turn(text, lang, last, raw)
        self._caller_activity()
        self._dispatch(text, voice)

    def on_dtmf(self, digit: str) -> None:
        self._caller_activity()
        if digit == "#":
            self._submit_digits()
            return
        self._digits.append(digit)
        self._set_timer("keypad", self._s.keypad_gap_s, self._submit_digits)

    def on_interrupt(self, utterance: str | None) -> None:
        # Interrupts only come while agent audio plays. If the running turn hasn't spoken, that audio was the
        # previous turn's: leave the running turn alone (the caller's next prompt merges into it, T8).
        active = self._active if self._active and self._active.committed else None
        if active:
            active.interrupted.set()
        target = active or self._last
        if target is None or target.heard is not None:
            return
        target.heard = utterance or ""
        if target.task and target.task.done():
            self._apply_heard(target)
        self._set_timer("interrupt_recovery", self._s.interrupt_recovery_s, lambda: self._spawn(self._recover()))

    def on_info(self, name: str | None, value: Any) -> None:
        on = _is_on(value)
        if name == "agentSpeaking":
            self._agent_speaking = on
            if on:
                self._cancel_timer("silence")
            elif self._active is None:  # T12
                self._flush_after_speaking()
                self._maybe_start_silence()
        elif name == "clientSpeaking":
            self._caller_speaking = on
            if on:
                self._cancel_timer("silence")
                self._cancel_timer("interrupt_recovery")
            else:
                self._maybe_start_silence()
                if self._cut_off and self._idle():  # speech that never became a prompt: still recover
                    self._set_timer("interrupt_recovery", self._s.interrupt_recovery_s, lambda: self._spawn(self._recover()))

    async def close(self) -> None:
        """Call ended. Pending after-speaking work (an SMS confirmation) still runs; hand-offs don't."""
        self._ended = True
        for handle in self._timers.values():
            handle.cancel()
        self._timers.clear()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._after_tasks, return_exceptions=True)
        await self._run_after_speaking()

    # ── prompt routing ──────────────────────────────────────────────────────

    def _dispatch(self, text: str, voice: Any) -> None:
        if self._ended:
            voice.end("call ended")
            return
        self._pending_prompts += 1
        self._spawn(self._handle_prompt(text, voice))

    async def _handle_prompt(self, text: str, voice: Any) -> None:
        try:
            async with self._lock:
                await self._route(text, voice)
        finally:
            self._pending_prompts -= 1
            self._maybe_start_silence()

    async def _route(self, text: str, voice: Any) -> None:
        allow_hold = True
        if self._held:  # T2: this prompt continues a held fragment
            held_text, held_voice, _ = self._held
            self._held = None
            self._cancel_timer("hold")
            held_voice.end("merged into next prompt")
            text, allow_hold = f"{held_text} {text}", False
            voice.span.set_attribute("turn.merged_text", text)

        decision = await self._decide(text, voice)
        active = self._active if self._active and not self._active.task.done() else None

        if decision.response == "backchannel" and (active or self._cut_off):  # T3
            self._note(voice, "dropped_backchannel")
            voice.end("dropped: backchannel")
            if self._cut_off and not active:
                await self._replay()
            return
        self._cut_off = None  # the caller has taken the floor

        if active:
            if active.committed:  # T9
                self._queue(text, voice)
                return
            await self._cancel(active)  # T8
            text = f"{active.text} {text}"
            voice.span.set_attribute("turn.merged_text", text)
            decision = await self._decide(text, voice)

        if allow_hold and decision.incomplete:  # T2
            self._held = (text, voice, decision)
            self._note(voice, "hold")
            self._set_timer("hold", self._s.hold_s, lambda: self._spawn(self._release_hold()))
            return
        await self._begin(text, voice, decision)

    async def _release_hold(self) -> None:
        async with self._lock:
            if not self._held:
                return
            text, voice, decision = self._held
            self._held = None
            await self._begin(text, voice, decision)

    def _queue(self, text: str, voice: Any) -> None:
        if self._queued:
            queued_text, queued_voice = self._queued
            queued_voice.end("merged into next prompt")
            text = f"{queued_text} {text}"
            voice.span.set_attribute("turn.merged_text", text)
        self._queued = (text, voice)
        self._note(voice, "queued")

    async def _cancel(self, turn: _Turn) -> None:
        turn.task.cancel()
        await asyncio.gather(turn.task, return_exceptions=True)
        del self._state.messages[turn.history_start:]  # it only added the caller's words, which get merged
        turn.voice.span.set_attribute("turn.cancelled_for_merge", True)

    async def _decide(self, text: str, voice: Any) -> policy.TurnDecision:
        started = time.perf_counter()
        try:
            with trace.use_span(voice.span, end_on_exit=False):  # the Clef span and decision.outcome land on this turn
                answers = await self._decider.ask(policy.build_state(self._agent_last(), text), policy.HOT_PATH)
        except Exception:
            logger.exception("decision client raised callSid=%s", self._state.call_sid)
            answers = None
        decision = policy.decide(answers, self._s.threshold)
        voice.span.set_attributes({
            **policy.trace_attributes(answers, decision),
            "decision.latency_ms": round((time.perf_counter() - started) * 1000, 1),
        })
        return decision

    # ── running a turn ──────────────────────────────────────────────────────

    async def _begin(self, text: str, voice: Any, decision: policy.TurnDecision) -> None:
        self._cancel_timer("silence")
        self._unclear_streak = policy.next_unclear_streak(self._unclear_streak, decision.response)  # T4
        self._caller_confirmed = decision.confirmed
        step = policy.repair_step(self._unclear_streak)
        voice.span.set_attributes({"controller.unclear_streak": self._unclear_streak, "controller.repair_step": step or "none"})

        if decision.wants_human or step == "handoff":  # T5 / end of the repair ladder → T16
            reason = "caller_asked" if decision.wants_human else "not_understood"
            self._note(voice, "handoff")
            self._state.messages.append(ConversationMessage(role="user", content=text))
            await self._say(phrases.HANDOFF)
            voice.end("handed off")
            self._after_speaking.append(lambda: self._end_session({"reason": reason}))
            return

        turn = _Turn(text, voice, len(self._state.messages))
        preamble = self._opener(turn, decision.opener_kind) if decision.opener_kind else None  # T5
        if preamble:
            self._note(voice, "opener")
        hooks = _Hooks(self, turn, phrases.REPAIR_DIRECTIVES.get(step))
        self._active = turn
        turn.task = self._spawn(self._run_turn(
            self._state, text, _TurnSender(self, turn), turn.interrupted, voice, hooks=hooks, preamble=preamble,
        ))
        turn.task.add_done_callback(lambda _: self._turn_done(turn))
        self._set_timer("still_checking", self._s.still_checking_s, lambda: self._spawn(self._still_checking(turn)))

    def _turn_spoke(self, turn: _Turn) -> None:
        turn.committed = True
        if self._active is turn and not turn.still_checked:  # T7 counts silence from the last word sent
            self._set_timer("still_checking", self._s.still_checking_s, lambda: self._spawn(self._still_checking(turn)))

    def _turn_done(self, turn: _Turn) -> None:
        self._cancel_timer("still_checking")
        if turn.heard is not None:
            self._apply_heard(turn)
        if self._active is turn:
            self._active = None
        if turn.voice.sent_text:
            self._last = turn
        if self._queued:  # T9
            text, voice = self._queued
            self._queued = None
            self._dispatch(text, voice)
        elif not turn.voice.sent_text or (turn.voice.fully_played and not self._agent_speaking):
            # No audio is coming for this turn, so no "agent stopped speaking" event will trigger T12
            self._flush_after_speaking()
            self._maybe_start_silence()

    def _opener(self, turn: _Turn, kind: str) -> str | None:
        if turn.opener_used:
            return None
        phrase = policy.pick(phrases.OPENERS[kind], self._used_phrases)
        if phrase:
            turn.opener_used = True
            self._used_phrases.add(phrase)
        return phrase

    async def _still_checking(self, turn: _Turn) -> None:  # T7
        if self._ended or self._active is not turn or turn.task.done() or turn.still_checked:
            return
        phrase = self._opener(turn, "tool") if not turn.committed else None
        if not phrase:
            phrase = policy.pick(phrases.STILL_CHECKING, self._used_phrases) or phrases.STILL_CHECKING[0]
            self._used_phrases.add(phrase)
        turn.still_checked = turn.committed = True
        await self._sender.speak(phrase + " ", last=False)
        turn.voice.text_sent(phrase + " ", False)
        self._state.messages.append(ConversationMessage(role="assistant", content=phrase))
        turn.voice.message_added()

    def _gate_tool(self, turn: _Turn, name: str, args: dict) -> ToolResult | None:
        turn.committed = True
        if name in policy.CONFIRM_TOOLS and self._caller_confirmed is False:  # T14
            turn.voice.span.add_event("tool refused: caller has not confirmed", {"tool": name})
            return ToolResult(tool_name=name, success=False, error=phrases.NEEDS_CONFIRMATION)
        if name in policy.AFTER_SPEAKING_TOOLS:  # T15
            self._after_speaking.append(lambda: self._run_tool(name, args, self._state))
            return ToolResult(tool_name=name, success=True, data={"status": phrases.SENT_AFTER_SPEAKING})
        return None

    # ── interrupts (T10, T11) ───────────────────────────────────────────────

    def _apply_heard(self, turn: _Turn) -> None:
        if turn.heard_applied:
            return
        turn.heard_applied = True
        msgs = self._state.messages
        idx = next((i for i in range(len(msgs) - 1, turn.history_start - 1, -1)
                    if msgs[i].role == "assistant" and not msgs[i].content.startswith(_TOOL_CALLS_PREFIX)), None)
        if idx is None:
            return
        full = msgs[idx].content
        heard = policy.heard_part(full, turn.heard)
        if heard == full.strip():
            return
        if heard:
            msgs[idx] = ConversationMessage(role="assistant", content=heard + "...")
        else:
            del msgs[idx]
        self._cut_off = (full, heard)
        turn.voice.span.set_attribute("turn.history_heard_only", heard)

    async def _recover(self) -> None:
        if self._cut_off and self._idle():
            await self._replay()

    async def _replay(self) -> None:
        full, heard = self._cut_off
        self._cut_off = None
        await self._say(f"{phrases.REPLAY_PREFIX} {policy.replay_text(full, heard)}")

    # ── silence (T12, T13) ──────────────────────────────────────────────────

    def _idle(self) -> bool:
        return not (self._ended or self._agent_speaking or self._caller_speaking or self._active
                    or self._held or self._queued or self._pending_prompts)

    def _maybe_start_silence(self) -> None:
        if self._idle():
            self._set_timer("silence", self._s.silence_s, lambda: self._spawn(self._on_silence()))

    def _caller_activity(self) -> None:
        self._cancel_timer("silence")
        self._cancel_timer("interrupt_recovery")
        self._silence_count = 0

    async def _on_silence(self) -> None:
        if not self._idle():
            return
        self._silence_count += 1
        step = policy.silence_step(self._silence_count)
        if step == "reprompt":
            question = policy.last_question(self._agent_last())
            text = phrases.SILENCE_REPROMPT.format(question=question) if question else phrases.SILENCE_REPROMPT_DEFAULT
        elif step == "nudge":
            text = phrases.SILENCE_NUDGE
        else:
            text = phrases.SILENCE_GOODBYE
            self._after_speaking.append(lambda: self._end_session(None))
        await self._say(text)

    def _submit_digits(self) -> None:
        self._cancel_timer("keypad")
        if self._digits:
            text = f"{phrases.KEYPAD_PREFIX} {''.join(self._digits)}"
            self._digits.clear()
            self.on_prompt(text)

    # ── speaking and ending ─────────────────────────────────────────────────

    async def _say(self, text: str) -> None:
        """Speak a complete utterance outside any LLM turn and record it as said."""
        self._last = None  # an interrupt of this utterance has no turn history to trim
        await self._sender.speak(text, last=True)
        self._state.messages.append(ConversationMessage(role="assistant", content=text))
        self._timeline.remember_agent_text(text)
        event_bus.publish(TranscriptEvent(call_sid=self._state.call_sid, role="assistant", text=text))
        trace.get_current_span().add_event("controller spoke", {"text": text})

    def _flush_after_speaking(self) -> None:
        if self._after_speaking:
            task = asyncio.ensure_future(self._run_after_speaking())
            self._after_tasks.add(task)
            task.add_done_callback(self._after_tasks.discard)

    async def _run_after_speaking(self) -> None:
        work, self._after_speaking = self._after_speaking, []
        for fn in work:
            try:
                await fn()
            except Exception:
                logger.exception("after-speaking work failed callSid=%s", self._state.call_sid)

    async def _end_session(self, handoff_data: dict | None) -> None:
        if self._ended:
            return
        self._ended = True
        await self._sender.end_session(handoff_data)

    def _agent_last(self) -> str:
        for m in reversed(self._state.messages):
            if m.role == "assistant" and not m.content.startswith(_TOOL_CALLS_PREFIX):
                return m.content
        return self._timeline.greeting_text or ""

    def _note(self, voice: Any, action: str) -> None:
        voice.span.set_attribute("controller.action", action)

    # ── plumbing ────────────────────────────────────────────────────────────

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_finished)
        return task

    def _task_finished(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("controller task failed callSid=%s", self._state.call_sid, exc_info=task.exception())

    def _set_timer(self, name: str, delay_s: float, fn: Callable[[], Any]) -> None:
        self._cancel_timer(name)
        if not self._ended:
            self._timers[name] = asyncio.get_running_loop().call_later(delay_s, fn)

    def _cancel_timer(self, name: str) -> None:
        handle = self._timers.pop(name, None)
        if handle:
            handle.cancel()
