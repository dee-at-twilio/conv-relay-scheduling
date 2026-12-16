"""
Per-call turn controller: decides who speaks and when.

Code makes every decision. The decision model (src/decision) only answers typed questions about the
caller's words, and the main LLM (conversation_graph) only understands and words replies. Rules:

  T0  caller prompt starts a turn → a filler (phrases.FILLERS, in rotation) at once, before either model; it has no bearing on the
      turn (doesn't commit it, isn't in history, an interrupt of it is ignored). Not while earlier agent audio
      plays or waits to play, and not after keypad digits
  T1  final prompt → the main model starts at once; one decision-model request (hard deadline) runs alongside it,
      and the model's first output (text or tool call) is held until the answer is in (TurnHooks.first_output)
  T2  utterance looks incomplete → hold the model's first output briefly (the model keeps working); a prompt in
      that time merges with it (T8)
  T3  backchannel ("okay", "mm-hm") while the agent holds the floor → drop it; if the agent was cut off, replay
  T4  vague answer → repair ladder: read back → two choices → keypad → hand off; misheard transcript → check the
      best guess, then ask to repeat (noisy line), then offer a person. The turn always still reaches the main model:
      its first round restarts with the directive
  T5  turn needs a lookup or booking change → acknowledgement as soon as the decision is in (if the profile has
      them); "human" → hand off
  T6  model starts a tool call before saying anything itself → opener of T5's kind (TurnHooks.tool_round_opener);
      none before a tool that plays its own line (end call, hand-off)
  T7  dead air mid-turn (agent audio off, nothing waiting to play) for a while → one "still checking" line
  T8  new prompt while the running turn hasn't spoken or used a tool → cancel it, merge, restart
  T9  new prompt while the running turn has committed → queue it, run it after
  T10 interrupt → history keeps only what the caller heard (of a turn, or of a line spoken outside one)
  T11 no prompt within the recovery window after an interrupt → replay the cut-off sentence
  T12 agent audio finished → run after-speaking work (SMS, hand-off, hang-up), start the silence timer
  T13 silence → re-ask, nudge, then say goodbye and end the call
  T14 booking tools are refused until the caller has confirmed (a misheard "yes" doesn't count). A short reply to an
      open question may be a sound-alike ("bye" for "buy"): unless the decision model says it answers the question, the
      turn gets a directive to check the answer it sounds like; otherwise an end-call tool is refused once per turn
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
    filler: bool = False              # T0: a filler (phrases.FILLERS) the moment a caller prompt starts a turn
    acknowledgements: bool = True     # T5: off for agents with nothing to look up (profile.acknowledgements)


@dataclass
class _Turn:
    text: str
    voice: Any              # VoiceTurn (trace span + playback accounting)
    history_start: int
    decision: policy.TurnDecision | None = None  # None until the decision model has answered (T1)
    allow_hold: bool = True  # False for a held fragment merged with its continuation: it isn't held again (T2)
    holding: bool = False    # T2 hold running: a new prompt merges with this turn
    hooks: Any = None
    interrupted: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    committed: bool = False  # has spoken or started a tool: can no longer be cancelled and merged
    filler_spoken: bool = False  # T0: the filler went out; until the turn commits, it's the only audio it has played
    round_spoke: bool = False  # the LLM round now running has sent text (earlier rounds' audio doesn't count)
    opener_kind: str | None = None  # what the decision model said the turn needs (T5); picks the tool opener (T6)
    opener_used: bool = False
    still_checked: bool = False
    end_checked: bool = False  # T14: an end-call tool has been refused once this turn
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
            self._c._turn_spoke(self._turn, token)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._c._sender, name)


class _Hooks:
    """conversation_graph.TurnHooks for one controlled turn."""

    def __init__(self, controller: TurnController, turn: _Turn, directive: str | None, cut_off_note: str | None):
        self._c, self._turn = controller, turn
        self.directive, self.cut_off_note = directive, cut_off_note
        self.filler_note: str | None = None  # set when the T0 filler is spoken
        self.opener_last = controller._s.opener_last

    async def first_output(self) -> str | None:  # T1
        return await self._c._first_output(self._turn)

    def tool_round_opener(self, name: str = "") -> str | None:  # T6
        if name in policy.OWN_LINE_TOOLS:  # 12-14 12:48: "One moment while I check." before ending the call
            return None
        return self._c._opener(self._turn, self._turn.opener_kind or "tool")

    def round_starting(self) -> None:
        self._c._round_starting(self._turn)

    def turn_finishing(self) -> None:
        if self._turn.heard is not None:  # while the turn span is still open, so its attributes are kept (T10)
            self._c._apply_heard(self._turn)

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
        self._queued: tuple[str, Any, policy.TurnDecision | None] | None = None  # decision None: ask again (merged)
        self._pending_prompts = 0
        self._cut_off: tuple[str, str] | None = None  # (agent message, part heard): for the next turn's note or T11
        # The last line spoken outside a turn (greeting, silence prompt, replay): an interrupt trims it like a turn (T10)
        self._said: ConversationMessage | None = None
        self._after_speaking: list[Callable[[], Awaitable[Any]]] = []
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._tasks: set[asyncio.Task] = set()
        self._after_tasks: set[asyncio.Task] = set()  # after-speaking work: awaited, never cancelled, at hang-up
        self._used_phrases: set[str] = set()
        self._fillers_said = 0  # T0: fillers rotate in order
        self._agent_speaking = False
        self._caller_speaking = False
        self._vague_streak = 0
        self._misheard_streak = 0
        self._silence_count = 0
        self._caller_confirmed: bool | None = None
        self._digits: list[str] = []
        self._ended = False

    def greeting_played(self, text: str) -> None:
        """The welcome greeting (TwiML) is playing. It goes into history, so the model knows what the caller has
        already heard, and an interrupt of it trims it to what was heard (T10)."""
        self._said = ConversationMessage(role="assistant", content=text)
        self._state.messages.append(self._said)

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
        if self._active and self._active.filler_spoken and not self._active.committed:
            return  # T0: only the filler has played; it just stops, and whatever the caller says merges (T8)
        # Interrupts only come while agent audio plays. If the running turn hasn't spoken, that audio was the
        # previous turn's: leave the running turn alone (the caller's next prompt merges into it, T8).
        active = self._active if self._active and self._active.committed else None
        if active and not active.round_spoke:
            # The audio cut off came from an earlier round of this turn (usually the opener, while a tool ran).
            # The round now running hasn't said anything yet, and its answer still needs saying.
            self._resume_after_cut_off(active, utterance or "")
            return
        if active:
            active.interrupted.set()
        target = active or self._last
        if target is None:  # the audio was a line spoken outside a turn
            self._cut_off_said(utterance or "")
            return
        if target.heard is not None:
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
                self._cancel_timer("still_checking")  # T7: audio playing is not dead air
            elif self._active is None:  # T12
                self._flush_after_speaking()
                self._maybe_start_silence()
            else:
                self._start_still_checking()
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

    def _dispatch(self, text: str, voice: Any, decision: policy.TurnDecision | None = None) -> None:
        if self._ended:
            voice.end("call ended")
            return
        self._pending_prompts += 1
        self._spawn(self._handle_prompt(text, voice, decision))

    async def _handle_prompt(self, text: str, voice: Any, decision: policy.TurnDecision | None) -> None:
        try:
            async with self._lock:
                await self._route(text, voice, decision)
        finally:
            self._pending_prompts -= 1
            self._maybe_start_silence()

    async def _route(self, text: str, voice: Any, decision: policy.TurnDecision | None = None) -> None:
        """`decision`: already asked for this exact text (a queued prompt), so don't ask again."""
        filler = not text.startswith(phrases.KEYPAD_PREFIX)  # T0: no filler after keypad digits
        active = self._active if self._active and not self._active.task.done() else None
        if not active:  # T1: the turn asks the decision model itself, alongside the main model
            await self._begin(text, voice, decision, filler=filler)
            return

        # A turn is already working, so the caller isn't waiting on this prompt: ask before routing it
        if decision is None:
            decision = await self._decide(text, voice)

        # T3: an "okay" while a turn is still working on its answer. After a cut-off it's a reply to being cut off,
        # so it goes to the main model with the cut-off note instead. During a T2 hold it continues the fragment.
        if (decision.response == "backchannel" and active.heard is None and not self._cut_off
                and not active.holding):
            self._note(voice, "dropped_backchannel")
            voice.end("dropped: backchannel")
            return

        if active.committed:  # T9
            self._queue(text, voice, decision)
            return
        allow_hold = not active.holding  # T2: a held fragment merged with its continuation isn't held again
        await self._cancel(active)  # T8
        text = f"{active.text} {text}"
        voice.span.set_attribute("turn.merged_text", text)
        await self._begin(text, voice, None, allow_hold, filler=filler)  # asks again about the merged text

    def _queue(self, text: str, voice: Any, decision: policy.TurnDecision) -> None:
        if self._queued:
            queued_text, queued_voice, _ = self._queued
            queued_voice.end("merged into next prompt")
            text, decision = f"{queued_text} {text}", None  # the answer was about the last part only: ask again
            voice.span.set_attribute("turn.merged_text", text)
        self._queued = (text, voice, decision)
        self._note(voice, "queued")

    async def _cancel(self, turn: _Turn) -> None:
        turn.voice.span.set_attribute("turn.cancelled_for_merge", True)  # before cancelling: that ends the span
        turn.voice.end("merged into next prompt")
        turn.task.cancel()
        await asyncio.gather(turn.task, return_exceptions=True)
        del self._state.messages[turn.history_start:]  # it only added the caller's words, which get merged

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

    async def _begin(self, text: str, voice: Any, decision: policy.TurnDecision | None = None,
                     allow_hold: bool = True, filler: bool = False) -> None:
        """Start the main model now. `decision` None: the turn asks the decision model alongside it (T1)."""
        self._cancel_timer("silence")
        cut_off_note = self._take_cut_off_note()  # the caller has taken the floor: nothing left to replay (T11)
        self._said = None  # later interrupts are about this turn's audio
        if cut_off_note:
            voice.span.set_attribute("controller.cut_off_note", cut_off_note)
        turn = _Turn(text, voice, len(self._state.messages), decision=decision, allow_hold=allow_hold)
        turn.hooks = _Hooks(self, turn, None, cut_off_note)
        self._active = turn
        if filler:
            await self._speak_filler(turn)  # before the main model starts, so it's always heard first
        turn.task = self._spawn(self._run_turn(
            self._state, text, _TurnSender(self, turn), turn.interrupted, voice, hooks=turn.hooks,
        ))
        turn.task.add_done_callback(lambda _: self._turn_done(turn))
        self._start_still_checking()

    async def _speak_filler(self, turn: _Turn) -> None:
        """T0: fills the wait while both models work, as its own utterance. It has no bearing on the turn: it doesn't
        commit it (a caller carrying on still merges, T8), isn't in history or the turn's sent text, and an interrupt
        of it is ignored. Skipped while earlier agent audio is playing or still waiting to play: the agent has the floor."""
        last = self._last
        if not self._s.filler or not phrases.FILLERS or self._agent_speaking or (last and not last.voice.ended):
            return
        phrase = phrases.FILLERS[self._fillers_said % len(phrases.FILLERS)]
        self._fillers_said += 1
        turn.filler_spoken = True
        turn.hooks.filler_note = phrases.FILLER_NOTE.format(filler=phrase)  # the model can't see it otherwise
        await self._sender.speak(phrase, last=True)
        turn.voice.filler_sent(phrase)

    async def _first_output(self, turn: _Turn) -> str | None:
        """T1: runs while the first LLM request is in flight; the model's first output waits for it.
        Acts on the decision: hand off (T5/T4), hold (T2), acknowledge (T5), directive (T4 → restart the round)."""
        voice = turn.voice
        decision = turn.decision or await self._decide(turn.text, voice)
        turn.decision, turn.opener_kind = decision, decision.opener_kind
        directive, step = self._apply_decision(voice, decision)
        # Skipped only when it confidently fits and is confidently clear. 12-15 13:58: "full" → "Four." was `answered`
        # 0.88 but `misheard` 0.56, and the model asked the licence question a third time.
        fits = decision.response in policy.FITS_QUESTION and decision.clarity == "clear"
        if (not directive and not fits
                and policy.may_be_misheard_answer(self._agent_last(before=turn.history_start), turn.text)):
            directive = phrases.SOUND_ALIKE_CHECK  # T14: before the model replies, not only at an end-call tool
            turn.end_checked = True  # one warning per turn: the end-call gate doesn't refuse again
            voice.span.set_attribute("controller.sound_alike_check", True)

        if decision.wants_human or step == "handoff":  # T5 / end of the repair ladder → T16
            reason = "caller_asked" if decision.wants_human else "not_understood"
            self._note(voice, "handoff")
            await self._speak_extra(turn, phrases.HANDOFF, last=True)
            self._after_speaking.append(lambda: self._end_session({"reason": reason}))
            return "stop"

        if turn.allow_hold and decision.incomplete:  # T2: the model keeps working; a new prompt merges (T8)
            self._note(voice, "hold")
            turn.holding = True
            await asyncio.sleep(self._s.hold_s)
            turn.holding = False

        if decision.opener_kind and self._s.acknowledgements:  # T5; a lookup is announced only on a tool call (T6)
            phrase = self._acknowledgement()
            if phrase:
                self._note(voice, "opener")
                await self._speak_extra(turn, phrase)

        if directive:  # T4: the request already in flight doesn't have it
            turn.hooks.directive = directive
            voice.span.add_event("llm round restarted with directive")
            return "restart"
        return None

    def _apply_decision(self, voice: Any, decision: policy.TurnDecision) -> tuple[str | None, str | None]:
        """Counters and confirmation state from this turn's decision. Returns (directive, repair step)."""
        self._vague_streak = policy.next_streak(self._vague_streak, decision.clarity, "vague")  # T4
        self._misheard_streak = policy.next_streak(self._misheard_streak, decision.clarity, "misheard")
        self._caller_confirmed = decision.confirmed  # T14
        step = policy.repair_step(self._vague_streak)
        # A misheard turn gets the misheard check instead of the vague ladder's step (only one directive per turn)
        misheard = policy.misheard_step(self._misheard_streak) if decision.clarity == "misheard" else None
        directive = phrases.MISHEARD_DIRECTIVES[misheard] if misheard else phrases.REPAIR_DIRECTIVES.get(step)
        voice.span.set_attributes({
            "controller.vague_streak": self._vague_streak,
            "controller.misheard_streak": self._misheard_streak,
            "controller.repair_step": f"misheard_{misheard}" if misheard else step or "none",
        })
        return directive, step

    async def _speak_extra(self, turn: _Turn, phrase: str, last: bool = False) -> None:
        """Controller words inside a running turn (acknowledgement, still-checking, hand-off). Not the model's
        round speaking: an interrupt of them doesn't stop the answer still to come (round_spoke stays False)."""
        turn.committed = True
        self._cancel_timer("still_checking")  # T7: text on its way is not dead air
        text = phrase if last else phrase + " "
        await self._sender.speak(text, last=last)
        turn.voice.text_sent(text, last)
        self._state.messages.append(ConversationMessage(role="assistant", content=phrase))
        turn.voice.message_added()

    def _turn_spoke(self, turn: _Turn, token: str) -> None:
        turn.committed = turn.round_spoke = True
        if token.strip():  # T7: text is on its way to the caller, so no dead air until it has played
            self._cancel_timer("still_checking")

    def _start_still_checking(self) -> None:
        """T7 counts dead air only: agent audio off and nothing sent that is still waiting to play. Started when a
        turn begins and whenever agent audio stops; stopped by agent audio starting or by new text."""
        turn = self._active
        if turn and not turn.still_checked and not turn.task.done() and not self._agent_speaking:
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
            text, voice, decision = self._queued
            self._queued = None
            self._dispatch(text, voice, decision)
        elif not turn.voice.sent_text or (turn.voice.fully_played and not self._agent_speaking):
            # No audio is coming for this turn, so no "agent stopped speaking" event will trigger T12
            self._flush_after_speaking()
            self._maybe_start_silence()

    def _acknowledgement(self) -> str | None:
        """T5. Doesn't use up the turn's opener, so a tool call can still announce the lookup (T6)."""
        phrase = policy.pick(phrases.ACKNOWLEDGEMENTS, self._used_phrases)
        if phrase:
            self._used_phrases.add(phrase)
        return phrase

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
        turn.still_checked = True
        await self._speak_extra(turn, phrase)

    def _gate_tool(self, turn: _Turn, name: str, args: dict) -> ToolResult | None:
        turn.committed = True
        if name in policy.CONFIRM_TOOLS and self._caller_confirmed is False:  # T14
            turn.voice.span.add_event("tool refused: caller has not confirmed", {"tool": name})
            return ToolResult(tool_name=name, success=False, error=phrases.NEEDS_CONFIRMATION)
        # T14: a short reply to an open question may be a sound-alike ("Bye." for "buy"). Refused once per turn; the
        # model takes it as an answer, checks, or calls again in the same turn if they clearly meant to end the call
        if (name in policy.END_CALL_TOOLS and not turn.end_checked
                and policy.may_be_misheard_answer(self._agent_last(before=turn.history_start), turn.text)):
            turn.end_checked = True
            turn.voice.span.add_event("tool refused: reply may be misheard", {"tool": name})
            return ToolResult(tool_name=name, success=False, error=phrases.CHECK_BEFORE_ENDING)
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
        heard = self._keep_heard(idx, turn.heard)
        if heard is not None:
            turn.voice.span.set_attribute("turn.history_heard_only", heard)

    def _cut_off_said(self, utterance: str) -> None:
        """T10 for a line spoken outside a turn: history keeps what was heard, the rest goes to the next turn's note."""
        said, self._said = self._said, None
        idx = next((i for i, m in enumerate(self._state.messages) if m is said), None) if said else None
        if idx is None:
            return
        if self._keep_heard(idx, utterance) is not None:
            trace.get_current_span().add_event("controller line cut off", {"heard": utterance})
            self._set_timer("interrupt_recovery", self._s.interrupt_recovery_s, lambda: self._spawn(self._recover()))

    def _keep_heard(self, idx: int, utterance: str | None) -> str | None:
        """History keeps only what was heard of the agent message at `idx`; the full text and the heard part are kept
        for the next turn's cut-off note or the T11 replay. Returns the heard part, or None if all of it was heard."""
        msgs = self._state.messages
        full = msgs[idx].content
        heard = policy.heard_part(full, utterance)
        if heard == full.strip():
            return None
        if heard:
            msgs[idx] = ConversationMessage(role="assistant", content=heard + "...")
        else:
            del msgs[idx]
        self._cut_off = (full, heard)
        return heard

    def _round_starting(self, turn: _Turn) -> None:
        """Before each LLM request of a turn. An interrupt during an earlier round cut off that round's audio
        only; this round's answer hasn't been said yet, so it must not stop on that interrupt."""
        turn.round_spoke = False
        if turn.interrupted.is_set():
            turn.interrupted.clear()
            self._resume_after_cut_off(turn, turn.heard)

    def _resume_after_cut_off(self, turn: _Turn, heard: str | None) -> None:
        """Earlier audio of a running turn was cut off, but the turn goes on to speak. History keeps only what
        was heard of it (T10); there's nothing to replay (T11), and a later interrupt is about the new audio."""
        if heard is not None:
            turn.heard = heard
            self._apply_heard(turn)
        turn.heard, turn.heard_applied = None, False
        self._cut_off = None
        self._cancel_timer("interrupt_recovery")

    def _take_cut_off_note(self) -> str | None:
        """What the caller heard and missed of the reply they cut off, for their next turn only (T10)."""
        if not self._cut_off:
            return None
        full, heard = self._cut_off
        self._cut_off = None
        self._cancel_timer("interrupt_recovery")
        unheard = policy.unheard_part(full, heard)
        if not unheard:
            return None
        if not heard:
            return phrases.CUT_OFF_NOTE_NOTHING_HEARD.format(unheard=unheard)
        return phrases.CUT_OFF_NOTE.format(heard=heard, unheard=unheard)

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
                    or self._queued or self._pending_prompts)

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
        self._last = None  # not a turn: an interrupt of it trims self._said instead
        await self._sender.speak(text, last=True)
        self._said = ConversationMessage(role="assistant", content=text)
        self._state.messages.append(self._said)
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

    def _agent_last(self, before: int | None = None) -> str:
        """The agent's last spoken message (before history index `before`, if given), else the greeting."""
        for m in reversed(self._state.messages[:before]):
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
