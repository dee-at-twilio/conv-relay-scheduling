from __future__ import annotations
import asyncio
import json
import logging
import time
from datetime import datetime

from openinference.semconv.trace import OpenInferenceSpanKindValues, SpanAttributes
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from src.events.event_bus import event_bus
from src.events.event_types import TranscriptEvent
from src.events.event_types import ToolCallEvent as ToolCallUIEvent
from src.llm.llm_service import stream_completion, TextToken, ToolCallEvent, ToolCallStart
from src.models.session import ConversationMessage, SessionState
from src.models.tools import ToolResult
from src.profiles import profile
from src.tools.registry import tool_registry
from src.twilio.relay_sender import ConversationRelaySender
from src.twilio.turn_timeline import VoiceTurn

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

_MAX_TOOL_ROUNDS = 5
_SENTENCE_ENDS = {".", "!", "?"}


class TurnHooks:
    """How a turn controller steers one turn. The defaults give plain, unsteered behaviour."""

    directive: str | None = None  # extra system instruction for this turn only
    cut_off_note: str | None = None  # what the caller cut off; placed before their words, in the order things happened
    filler_note: str | None = None   # what was already said to the caller's words (T0); placed after them
    opener_last: bool = False     # send openers as a complete utterance (True) or let the reply flow on (False)

    async def first_output(self) -> str | None:
        """Awaited alongside the first LLM request; the model's first output (text or tool call) waits for it.
        None: go ahead. "restart": run that round again (with the directive just set). "stop": end the turn
        (the hook has said what's needed)."""
        return None

    def tool_round_opener(self, name: str = "") -> str | None:
        """Called when the model starts a tool call (`name`) before saying anything this turn."""
        return None

    def round_starting(self) -> None:
        """Called before each LLM request."""

    def turn_finishing(self) -> None:
        """Called once the turn has sent all its text, before its span can end."""

    async def gate_tool(self, name: str, args: dict) -> ToolResult | None:
        """Return a result to use instead of running the tool, or None to run it."""
        return None

    def max_rounds_reached(self) -> str:
        return "I'm sorry, I wasn't able to complete that. Let me transfer you to someone who can help."


def _build_messages(state: SessionState, note: str | None = None,
                    before: ConversationMessage | None = None, after: tuple[str | None, ...] = ()) -> list[dict]:
    """
    OpenAI requires every assistant tool_call to be answered by a tool message directly after it.
    Overlapping turns can interleave other messages into the shared history, or read it while a tool
    is still running, so tool results are re-attached to their call and unanswered calls are left out.
    `note` is added as a system message directly before the `before` message, and each of `after` directly after it:
    in later rounds of the turn they stay with the caller's words instead of following a tool result (12-15 14:51:
    the sound-alike directive after TransferToAgent's result made the model ask the licence question again).
    """
    results = {m.tool_call_id: m.content or "" for m in state.messages if m.role == "tool" and m.tool_call_id}
    messages = [{"role": "system", "content": profile.build_prompt(state)}]
    for m in state.messages:
        if note and m is before:
            messages.append({"role": "system", "content": note})
        if m.role == "assistant" and m.content and m.content.startswith('{"tool_calls":'):
            answered = [tc for tc in json.loads(m.content)["tool_calls"] if tc["id"] in results]
            if answered:
                messages.append({"role": "assistant", "content": None, "tool_calls": answered})
                messages.extend({"role": "tool", "tool_call_id": tc["id"], "content": results[tc["id"]]}
                                for tc in answered)
        elif m.role != "tool":  # a tool message is emitted right after its tool_calls message above
            messages.append({"role": m.role, "content": m.content or ""})
        if m is before:
            messages.extend({"role": "system", "content": a} for a in after if a)
    return messages


async def _run_traced_tool(name: str, state: SessionState) -> ToolResult:
    with tracer.start_as_current_span(f"tool: {name}", attributes={
        SpanAttributes.OPENINFERENCE_SPAN_KIND: OpenInferenceSpanKindValues.TOOL.value,
        SpanAttributes.TOOL_NAME: name,
        SpanAttributes.INPUT_VALUE: "{}",
        SpanAttributes.INPUT_MIME_TYPE: "application/json",
        "tool.at_call_start": True,
    }) as span:
        result = await tool_registry.run(name, {}, state)
        span.set_attribute(SpanAttributes.OUTPUT_VALUE, json.dumps(result.model_dump()))
        span.set_attribute(SpanAttributes.OUTPUT_MIME_TYPE, "application/json")
        span.set_attribute("tool.success", result.success)
        if not result.success:
            span.set_status(Status(StatusCode.ERROR, result.error or "tool failed"))
        return result


def _spoken_time(iso: str) -> str:
    dt = datetime.fromisoformat(iso)
    return f"{dt:%A}, {dt:%B} {dt.day} at {dt:%I:%M %p}".replace(" 0", " ")


async def load_caller_context(state: SessionState) -> None:
    """Look the caller up while the greeting plays, through the same tools the model uses (so state.patient_id and
    patient_name are set as usual), and keep a plain-language summary for the system prompt. On a tool error the
    summary is left out and the model looks the caller up itself, as before."""
    patient = await _run_traced_tool("lookup_patient", state)
    if not patient.success:
        if (patient.error or "").startswith("Patient not found"):
            state.caller_context = ("- No patient record matches the caller's phone number. Ask for their name, "
                                    "then call register_patient.")
        return
    appointments = await _run_traced_tool("get_patient_appointments", state)
    if not appointments.success:
        return
    lines = [f"- The caller is {state.patient_name}, a registered patient (found from their phone number)."]
    booked = appointments.data.get("appointments", [])
    if not booked:
        lines.append("- They have no booked appointments.")
    for a in booked:
        lines.append(f"- Appointment with {a['provider_name']} on {_spoken_time(a['start'])}, {a['status']} "
                     f"(appointment_id {a['appointment_id']}, provider_id {a['provider_id']}).")
    state.caller_context = "\n".join(lines)


async def process_turn(
    state: SessionState,
    user_text: str,
    sender: ConversationRelaySender,
    interrupted: asyncio.Event,
    turn: VoiceTurn,
    hooks: TurnHooks | None = None,
) -> None:
    # The turn span is owned by TurnTimeline (it outlives processing until the agent stops speaking);
    # make it current here so llm and tool spans nest under it.
    hooks = hooks or TurnHooks()
    with trace.use_span(turn.span, end_on_exit=False):
        turn.processing_started(len(state.messages))
        try:
            await _run_turn(state, user_text, sender, interrupted, turn, hooks)
            if turn.sent_text:
                turn.span.set_attribute(SpanAttributes.OUTPUT_VALUE, turn.sent_text)
        except Exception as exc:
            # Runs as a fire-and-forget task: without this the error is only "never retrieved" and the caller hears silence
            logger.exception("turn failed callSid=%s", state.call_sid)
            turn.span.record_exception(exc)
            turn.span.set_status(Status(StatusCode.ERROR, f"turn failed: {type(exc).__name__}"))
            try:
                await _say(sender, turn, "I'm sorry, something went wrong. Could you say that again?", last=True)
            except Exception:
                logger.exception("could not send apology callSid=%s", state.call_sid)
        finally:
            hooks.turn_finishing()
            turn.processing_finished(len(state.messages))


def _add(state: SessionState, turn: VoiceTurn, message: ConversationMessage) -> None:
    """Append to the shared history, counting it as this turn's (so traces can spot other turns' writes)."""
    state.messages.append(message)
    turn.message_added()


async def _say(sender: ConversationRelaySender, turn: VoiceTurn, text: str, last: bool) -> None:
    await sender.speak(text, last=last)
    turn.text_sent(text, last)


_END = object()


async def _gate(hooks: TurnHooks, events) -> tuple[str | None, object]:
    """Run hooks.first_output() while the model's first output is on its way, and hold that output until it
    returns. Returns (action, first event). With an action the first event is dropped: the caller closes the stream."""
    gate = asyncio.ensure_future(hooks.first_output())
    first = asyncio.ensure_future(anext(events, _END))
    try:
        await asyncio.wait({gate, first}, return_when=asyncio.FIRST_COMPLETED)
        action = await gate  # usually done first: the decision model answers well before the model's first token
        return (action, _END) if action else (None, await first)
    finally:
        for f in (gate, first):
            if not f.done():
                f.cancel()
        await asyncio.gather(gate, first, return_exceptions=True)


async def _prepend(first: object, rest):
    if first is not _END:
        yield first
    async for event in rest:
        yield event


async def _run_turn(
    state: SessionState,
    user_text: str,
    sender: ConversationRelaySender,
    interrupted: asyncio.Event,
    turn: VoiceTurn,
    hooks: TurnHooks,
) -> None:
    caller_words = ConversationMessage(role="user", content=user_text)
    _add(state, turn, caller_words)
    tools = profile.tools.get_openai_schema()
    spoke = False  # the model (or a tool opener) has said something this turn; an acknowledgement doesn't count
    gated = False  # hooks.first_output has run (once per turn, on the first round)

    round_num = 0
    while round_num < _MAX_TOOL_ROUNDS:
        hooks.round_starting()  # an interrupt of earlier audio (the opener) mustn't stop this round's answer
        messages = _build_messages(state, hooks.cut_off_note, before=caller_words,
                                   after=(hooks.filler_note, hooks.directive))
        turn.llm_round(round_num, len(state.messages))
        reply_tokens: list[str] = []
        tool_calls: list[ToolCallEvent] = []
        sentence_buf: list[str] = []
        llm_started = time.perf_counter()

        try:
            events = stream_completion(messages, tools=tools, interrupted=interrupted)
            if not gated:
                gated = True
                try:
                    action, first = await _gate(hooks, events)
                except BaseException:  # e.g. cancelled during a hold to merge with the next prompt (T8)
                    await events.aclose()
                    raise
                if action:
                    await events.aclose()
                    if action == "stop":
                        return
                    continue  # "restart": same round again, now with the directive
                events = _prepend(first, events)
            async for event in events:
                if isinstance(event, TextToken):
                    reply_tokens.append(event.content)
                    sentence_buf.append(event.content)
                    spoke = True
                    await _say(sender, turn, event.content, last=False)
                    joined = "".join(sentence_buf)
                    if any(joined.rstrip().endswith(p) for p in _SENTENCE_ENDS):
                        sentence = joined.strip()
                        if sentence:
                            event_bus.publish(TranscriptEvent(call_sid=state.call_sid, role="assistant", text=sentence))
                        sentence_buf = []
                elif isinstance(event, ToolCallStart):
                    # The model is going quiet to call a tool; say so, unless it has already said something.
                    # The controller's acknowledgement (T5) doesn't count: it didn't promise a lookup.
                    if not spoke:
                        opener = hooks.tool_round_opener(event.name)
                        if opener:
                            spoke = True
                            await _say(sender, turn, opener + " ", last=hooks.opener_last)
                            reply_tokens.append(opener)
                elif isinstance(event, ToolCallEvent):
                    tool_calls.append(event)
        except Exception as exc:
            logger.exception("LLM stream error callSid=%s round=%d", state.call_sid, round_num)
            turn.span.record_exception(exc)
            turn.span.set_status(Status(StatusCode.ERROR, "LLM stream error"))
            await _say(sender, turn, "I'm sorry, something went wrong. Please hold.", last=True)
            return
        finally:
            turn.add_llm_ms((time.perf_counter() - llm_started) * 1000)

        remainder = "".join(sentence_buf).strip()
        if remainder:
            event_bus.publish(TranscriptEvent(call_sid=state.call_sid, role="assistant", text=remainder))

        full_reply = "".join(reply_tokens)
        if full_reply:
            _add(state, turn, ConversationMessage(role="assistant", content=full_reply))

        if tool_calls:
            tool_calls_payload = [
                {"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}
                for tc in tool_calls
            ]
            _add(state, turn, ConversationMessage(
                role="assistant",
                content=json.dumps({"tool_calls": tool_calls_payload}),
            ))

        if not tool_calls:
            await _say(sender, turn, "", last=True)
            logger.info("turn complete callSid=%s rounds=%d reply_len=%d", state.call_sid, round_num + 1, len(full_reply))
            return

        for tc in tool_calls:
            logger.info("executing tool=%s callSid=%s", tc.name, state.call_sid)
            with tracer.start_as_current_span(f"tool: {tc.name}", attributes={
                SpanAttributes.OPENINFERENCE_SPAN_KIND: OpenInferenceSpanKindValues.TOOL.value,
                SpanAttributes.TOOL_NAME: tc.name,
                SpanAttributes.INPUT_VALUE: json.dumps(tc.arguments),
                SpanAttributes.INPUT_MIME_TYPE: "application/json",
            }) as tool_span:
                tool_started = time.perf_counter()
                try:
                    result = await hooks.gate_tool(tc.name, tc.arguments) or await profile.tools.run(tc.name, tc.arguments, state)
                finally:
                    turn.add_tools_ms((time.perf_counter() - tool_started) * 1000)
                result_json = json.dumps(result.model_dump())
                tool_span.set_attribute(SpanAttributes.OUTPUT_VALUE, result_json)
                tool_span.set_attribute(SpanAttributes.OUTPUT_MIME_TYPE, "application/json")
                tool_span.set_attribute("tool.success", result.success)
                if not result.success:
                    tool_span.set_status(Status(StatusCode.ERROR, result.error or "tool failed"))
            event_bus.publish(ToolCallUIEvent(
                call_sid=state.call_sid,
                tool_name=tc.name,
                arguments=tc.arguments,
                result=result.data,
                success=result.success,
            ))
            _add(state, turn, ConversationMessage(
                role="tool",
                content=result_json,
                tool_call_id=tc.id,
                tool_name=tc.name,
            ))

        if state.pending_language_switch:
            new_lang = state.pending_language_switch
            state.pending_language_switch = None
            logger.info("switching language callSid=%s %s→%s", state.call_sid, state.language, new_lang)
            await sender.switch_language(new_lang, new_lang)
            state.language = new_lang
        round_num += 1

    logger.warning("hit max tool rounds callSid=%s", state.call_sid)
    await _say(sender, turn, hooks.max_rounds_reached(), last=True)
