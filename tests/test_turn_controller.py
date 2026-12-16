"""Turn-controller rules (T0–T16) against fakes: no network, no LLM, no Twilio."""
import asyncio
import unittest
from types import SimpleNamespace

from src.decision import phrases
from src.decision.client import Answer, NullClient
from src.models.session import ConversationMessage, SessionState
from src.models.tools import ToolResult
from src.orchestration.turn_controller import ControllerSettings, TurnController

SLOW = 10.0  # timers a test isn't about
F = phrases.FILLERS


class FakeSpan:
    def __init__(self):
        self.attrs, self.events = {}, []

    def set_attribute(self, key, value):
        self.attrs[key] = value

    def set_attributes(self, attrs):
        self.attrs.update(attrs)

    def add_event(self, name, attributes=None):
        self.events.append(name)


class FakeVoice:
    def __init__(self, text):
        self.text, self.span, self.sent, self.ended = text, FakeSpan(), [], None

    @property
    def sent_text(self):
        return "".join(self.sent).strip()

    fully_played = False
    filler = None

    def text_sent(self, token, last):
        self.sent.append(token)

    def filler_sent(self, text):
        self.filler = text

    def message_added(self):
        pass

    def end(self, reason, end_ns=None):
        self.ended = self.ended or reason


class FakeTimeline:
    greeting_text = "Hello. How can I help you today?"

    def __init__(self):
        self.turns = []

    def start_turn(self, text, lang=None, last=None, raw=None):
        voice = FakeVoice(text)
        self.turns.append(voice)
        return voice

    def remember_agent_text(self, text):
        pass


class FakeSender:
    def __init__(self):
        self.spoken, self.lasts, self.end_calls = [], [], []

    async def speak(self, token, last=False, **kwargs):
        self.spoken.append(token)
        self.lasts.append(last)

    async def end_session(self, handoff_data=None):
        self.end_calls.append(handoff_data)


class FakeDecider:
    """Answers keyed by the caller's text: {"text": {"turn_need": ("lookup", 0.9), ...}}.
    `release`: if given, answers only once it's set (a decision model slower than the main model)."""

    def __init__(self, by_text=None, release=None):
        self.by_text, self.asked, self.release = by_text or {}, [], release

    async def ask(self, state, questions):
        self.asked.append(state["caller_message"])
        if self.release:
            await self.release.wait()
        answers = self.by_text.get(state["caller_message"])
        return {k: Answer(*v) for k, v in answers.items()} if answers else None


class FakeGraph:
    """Stands in for conversation_graph.process_turn. Behaviours are keyed by the caller's text.
    Like the real one, the model's first output waits for hooks.first_output() (T1)."""

    def __init__(self):
        self.calls, self.behaviours, self.gate_results = [], {}, []

    async def __call__(self, state, text, sender, interrupted, voice, hooks=None):
        self.calls.append(SimpleNamespace(text=text, hooks=hooks))
        self.interrupted = interrupted
        state.messages.append(ConversationMessage(role="user", content=text))
        if await hooks.first_output() == "stop":
            return
        await self.behaviours.get(text, reply("Sure."))(self, state, sender, voice, hooks)


def reply(text, before=None, after=None, tool=None):
    async def behaviour(graph, state, sender, voice, hooks):
        if before:
            await before.wait()
        if tool:
            graph.gate_results.append(await hooks.gate_tool(tool, {}))
        if text:
            await sender.speak(text)
            voice.text_sent(text, True)
            state.messages.append(ConversationMessage(role="assistant", content=text))
        if after:
            await after.wait()
    return behaviour


async def settle(seconds=0.02):
    await asyncio.sleep(seconds)


class ControllerTest(unittest.IsolatedAsyncioTestCase):
    def make(self, decider=None, **timers):
        settings = dict(hold_s=SLOW, interrupt_recovery_s=SLOW, silence_s=SLOW, still_checking_s=SLOW, keypad_gap_s=SLOW)
        settings.update(timers)
        self.state = SessionState(call_sid="CA1", from_number="+1", to_number="+2")
        self.sender, self.timeline, self.graph = FakeSender(), FakeTimeline(), FakeGraph()
        self.tools_run = []

        async def run_tool(name, args, state):
            self.tools_run.append(name)
            return ToolResult(tool_name=name, success=True)

        self.c = TurnController(self.state, self.sender, self.timeline, decider or NullClient(), self.graph,
                                run_tool, ControllerSettings(**settings))
        return self.c

    async def asyncTearDown(self):
        await self.c.close()

    def users(self):
        return [m.content for m in self.state.messages if m.role == "user"]

    async def test_T5_acknowledges_at_once_and_announces_lookup_only_on_a_tool_call(self):
        c = self.make(FakeDecider({"when is my appointment": {"turn_need": ("lookup", 0.95)}}))
        c.on_prompt("when is my appointment")
        await settle()
        call = self.graph.calls[0]
        self.assertIn(self.sender.spoken[0].strip(), phrases.ACKNOWLEDGEMENTS)  # true whether or not a lookup follows
        self.assertEqual(self.sender.spoken[1], "Sure.")  # the acknowledgement comes before the model's reply
        self.assertIn(call.hooks.tool_round_opener(), phrases.OPENERS["lookup"])  # the model started a tool call

    async def test_T1_no_decision_model_means_no_opener(self):
        c = self.make()
        c.on_prompt("when is my appointment")
        await settle()
        self.assertEqual(self.sender.spoken, ["Sure."])

    async def test_T1_model_starts_before_the_decision_and_its_output_waits_for_it(self):
        release = asyncio.Event()
        c = self.make(FakeDecider(release=release))
        c.on_prompt("when is my appointment")
        await settle()
        self.assertEqual([call.text for call in self.graph.calls], ["when is my appointment"])  # already running
        self.assertEqual(self.sender.spoken, [])  # but nothing said before the answer is in
        release.set()
        await settle()
        self.assertEqual(self.sender.spoken, ["Sure."])

    async def test_T3_backchannel_dropped_while_agent_holds_floor(self):
        hold = asyncio.Event()
        c = self.make(FakeDecider({"okay": {"response": ("backchannel", 0.9)}}))
        self.graph.behaviours["book tuesday"] = reply("One moment.", after=hold)
        c.on_prompt("book tuesday")
        await settle()
        c.on_prompt("okay")
        await settle()
        hold.set()
        await settle()
        self.assertEqual(len(self.graph.calls), 1)
        self.assertEqual(self.timeline.turns[1].ended, "dropped: backchannel")

    async def test_T8_uncommitted_turn_cancelled_and_merged(self):
        never = asyncio.Event()
        c = self.make()
        self.graph.behaviours["I need to"] = reply("", before=never)
        c.on_prompt("I need to")
        await settle()
        c.on_prompt("reschedule")
        await settle()
        self.assertEqual(self.graph.calls[-1].text, "I need to reschedule")
        self.assertEqual(self.users(), ["I need to reschedule"])

    async def test_T9_committed_turn_queues_next_prompt(self):
        hold = asyncio.Event()
        c = self.make()
        self.graph.behaviours["book tuesday"] = reply("Let me check.", after=hold)
        c.on_prompt("book tuesday")
        await settle()
        c.on_prompt("or friday")
        await settle()
        self.assertEqual(len(self.graph.calls), 1)
        hold.set()
        await settle()
        self.assertEqual([call.text for call in self.graph.calls], ["book tuesday", "or friday"])

    async def test_T9_queued_prompt_asks_decision_model_once(self):
        hold = asyncio.Event()
        decider = FakeDecider()
        c = self.make(decider)
        self.graph.behaviours["book tuesday"] = reply("Let me check.", after=hold)
        c.on_prompt("book tuesday")
        await settle()
        c.on_prompt("or friday")
        await settle()
        hold.set()
        await settle()
        self.assertEqual(decider.asked, ["book tuesday", "or friday"])

    async def test_T10_interrupted_opener_does_not_stop_the_answer(self):
        looked_up = asyncio.Event()
        c = self.make(interrupt_recovery_s=0.03)
        stopped = []

        async def opener_then_answer(graph, state, sender, voice, hooks):
            hooks.round_starting()
            await sender.speak("Let me check that. ")
            voice.text_sent("Let me check that. ", False)
            state.messages.append(ConversationMessage(role="assistant", content="Let me check that."))
            await looked_up.wait()  # the tool runs
            hooks.round_starting()
            stopped.append(graph.interrupted.is_set())
            await reply("You have two appointments.")(graph, state, sender, voice, hooks)
            hooks.turn_finishing()

        self.graph.behaviours["my appointments"] = opener_then_answer
        c.on_prompt("my appointments")
        await settle()
        c.on_interrupt("Let me")  # the caller talks over the opener
        looked_up.set()
        await settle(0.06)
        self.assertEqual(stopped, [False])
        assistant = [m.content for m in self.state.messages if m.role == "assistant"]
        self.assertEqual(assistant, ["Let me...", "You have two appointments."])
        self.assertFalse(any(s.startswith(phrases.REPLAY_PREFIX) for s in self.sender.spoken))

    async def test_T2_fragment_held_and_merged(self):
        c = self.make(FakeDecider({"I want to see": {"complete": (False, 0.9)}}))
        c.on_prompt("I want to see")
        await settle()
        c.on_prompt("Dr Lee")
        await settle()
        # The model started on the fragment while it was held; the continuation cancelled it and merged (T8)
        self.assertEqual([call.text for call in self.graph.calls], ["I want to see", "I want to see Dr Lee"])
        self.assertEqual(self.timeline.turns[0].ended, "merged into next prompt")
        self.assertEqual(self.users(), ["I want to see Dr Lee"])
        self.assertEqual(self.sender.spoken, ["Sure."])

    async def test_T2_hold_released_after_timeout(self):
        c = self.make(FakeDecider({"I want to see": {"complete": (False, 0.9)}}), hold_s=0.03)
        c.on_prompt("I want to see")
        await settle(0.08)
        self.assertEqual([call.text for call in self.graph.calls], ["I want to see"])
        self.assertEqual(self.sender.spoken, ["Sure."])

    async def test_T2_backchannel_during_hold_continues_the_fragment(self):
        c = self.make(FakeDecider({"I want to see": {"complete": (False, 0.9)},
                                   "okay": {"response": ("backchannel", 0.9)}}))
        c.on_prompt("I want to see")
        await settle()
        c.on_prompt("okay")
        await settle()
        self.assertEqual(self.graph.calls[-1].text, "I want to see okay")

    async def test_T13_silence_ladder_ends_call(self):
        c = self.make(silence_s=0.03)
        for expected in ("How can I help you today?", phrases.SILENCE_NUDGE, phrases.SILENCE_GOODBYE):
            c.on_info("agentSpeaking", "on")
            c.on_info("agentSpeaking", "off")
            await settle(0.06)
            self.assertEqual(self.sender.spoken[-1], expected)
        self.assertEqual(self.sender.end_calls, [])
        c.on_info("agentSpeaking", "on")
        c.on_info("agentSpeaking", "off")  # goodbye finished playing
        await settle()
        self.assertEqual(self.sender.end_calls, [None])

    async def test_T13_prompt_resets_silence(self):
        c = self.make(silence_s=0.03)
        c.on_info("agentSpeaking", "off")
        await settle(0.06)
        c.on_prompt("hi")
        await settle()
        c.on_info("agentSpeaking", "off")
        await settle(0.06)
        self.assertNotIn(self.sender.spoken[-1], (phrases.SILENCE_NUDGE, phrases.SILENCE_GOODBYE))  # step 1 again

    async def test_T10_T11_history_keeps_heard_part_and_replays(self):
        c = self.make(interrupt_recovery_s=0.03)
        full = "Your appointment is on Tuesday at 3pm. Would you like a reminder?"
        self.graph.behaviours["when is it"] = reply(full)
        c.on_prompt("when is it")
        await settle()
        c.on_info("agentSpeaking", "on")
        c.on_interrupt("Your appointment is on Tuesday")
        c.on_info("agentSpeaking", "off")
        assistant = [m.content for m in self.state.messages if m.role == "assistant"]
        self.assertEqual(assistant, ["Your appointment is on Tuesday..."])
        await settle(0.06)
        self.assertEqual(self.sender.spoken[-1], f"{phrases.REPLAY_PREFIX} {full}")

    async def test_T10_interrupted_controller_line_keeps_heard_part(self):
        # 12-14 12:06: the silence prompt was cut off at "Sorry," but history said it was all heard
        c = self.make(silence_s=0.03)
        self.state.messages.append(ConversationMessage(role="assistant", content="Is now a good time for you?"))
        c.on_info("agentSpeaking", "off")
        await settle(0.06)  # T13 re-asks
        self.assertEqual(self.sender.spoken[-1], "Is now a good time for you?")
        c.on_info("agentSpeaking", "on")
        c.on_interrupt("Is now")
        c.on_info("agentSpeaking", "off")
        c.on_prompt("okay but you're talking over me")
        await settle()
        assistant = [m.content for m in self.state.messages if m.role == "assistant"]
        self.assertEqual(assistant[:2], ["Is now a good time for you?", "Is now..."])
        note = self.graph.calls[-1].hooks.cut_off_note
        self.assertIn('They did not hear: "a good time for you?"', note)

    async def test_T10_interrupted_greeting_keeps_heard_part(self):
        c = self.make()
        c.greeting_played("Hi, it's Carla. Have you got a minute?")
        c.on_interrupt("Hi, it's Carla.")
        c.on_prompt("who?")
        await settle()
        self.assertEqual(self.state.messages[0].content, "Hi, it's Carla....")
        self.assertIn("Have you got a minute?", self.graph.calls[-1].hooks.cut_off_note)

    async def test_T10_next_turn_is_told_what_was_cut_off(self):
        c = self.make()
        self.graph.behaviours["when is it"] = reply("Your appointment is on Tuesday at 3pm with Dr Lee.")
        c.on_prompt("when is it")
        await settle()
        c.on_interrupt("Your appointment is on Tuesday")
        c.on_prompt("go on")
        await settle()
        note = self.graph.calls[-1].hooks.cut_off_note
        self.assertIn('They heard: "Your appointment is on Tuesday"', note)
        self.assertIn('They did not hear: "at 3pm with Dr Lee."', note)
        self.assertIsNone(self.graph.calls[-1].hooks.directive)
        c.on_prompt("thanks")
        await settle()
        self.assertIsNone(self.graph.calls[-1].hooks.cut_off_note)  # only the turn right after the cut-off

    async def test_T3_okay_after_cut_off_goes_to_the_model(self):
        c = self.make(FakeDecider({"okay": {"response": ("backchannel", 0.9)}}), interrupt_recovery_s=0.03)
        self.graph.behaviours["when is it"] = reply("Your appointment is on Tuesday at 3pm.")
        c.on_prompt("when is it")
        await settle()
        c.on_interrupt("Your appointment")
        c.on_prompt("okay")
        await settle(0.06)
        self.assertEqual([call.text for call in self.graph.calls], ["when is it", "okay"])
        self.assertIn('They did not hear: "is on Tuesday at 3pm."', self.graph.calls[-1].hooks.cut_off_note)
        self.assertFalse(any(s.startswith(phrases.REPLAY_PREFIX) for s in self.sender.spoken))

    async def test_T11_real_prompt_cancels_replay(self):
        c = self.make(interrupt_recovery_s=0.03)
        self.graph.behaviours["when is it"] = reply("Your appointment is on Tuesday at 3pm.")
        c.on_prompt("when is it")
        await settle()
        c.on_interrupt("Your appointment")
        c.on_prompt("actually cancel it")
        await settle(0.06)
        self.assertFalse(any(s.startswith(phrases.REPLAY_PREFIX) for s in self.sender.spoken))

    async def test_T14_booking_refused_until_confirmed(self):
        c = self.make(FakeDecider({
            "book 3pm tuesday": {"response": ("answered", 0.9)},
            "yes": {"response": ("confirmed", 0.9)},
        }))
        self.graph.behaviours["book 3pm tuesday"] = reply("Shall I book it?", tool="schedule_appointment")
        self.graph.behaviours["yes"] = reply("Booked.", tool="schedule_appointment")
        c.on_prompt("book 3pm tuesday")
        await settle()
        c.on_prompt("yes")
        await settle()
        refused, allowed = self.graph.gate_results
        self.assertFalse(refused.success)
        self.assertIsNone(allowed)

    async def test_T14_misheard_yes_does_not_confirm(self):
        c = self.make(FakeDecider({"yes": {"response": ("confirmed", 0.9), "clarity": ("misheard", 0.9)}}))
        self.graph.behaviours["yes"] = reply("Booked.", tool="schedule_appointment")
        c.on_prompt("yes")
        await settle()
        self.assertFalse(self.graph.gate_results[0].success)

    async def test_T4_misheard_checks_and_never_drops(self):
        texts = ["tuesday at the bar", "bar the at", "the the"]
        c = self.make(FakeDecider({**{t: {"clarity": ("misheard", 0.9)} for t in texts},
                                   "tuesday at two": {"clarity": ("clear", 0.9)},
                                   "uh at the": {"clarity": ("misheard", 0.9)}}))
        for t in [*texts, "tuesday at two", "uh at the"]:
            c.on_prompt(t)
            await settle()
        self.assertEqual([call.text for call in self.graph.calls], [*texts, "tuesday at two", "uh at the"])
        self.assertEqual([call.hooks.directive for call in self.graph.calls], [
            phrases.MISHEARD_DIRECTIVES["check"], phrases.MISHEARD_DIRECTIVES["noisy"],
            phrases.MISHEARD_DIRECTIVES["offer_person"], None,
            phrases.MISHEARD_DIRECTIVES["check"],  # a clear answer reset the streak
        ])
        self.assertEqual(self.sender.end_calls, [])

    async def test_T14_short_reply_to_a_question_gets_the_sound_alike_check(self):
        # 12-15 11:48: "buy a car, or refinance?" → "Bye." → a call-back offer, with no tool call for the gate to see
        c = self.make()
        c.greeting_played("Are you looking to buy a car, or refinance the one you have?")
        self.graph.behaviours["Bye."] = reply("", tool="end_call_without_callback")
        c.on_prompt("Bye.")
        await settle()
        self.assertEqual(self.graph.calls[0].hooks.directive, phrases.SOUND_ALIKE_CHECK)
        self.assertEqual(self.graph.gate_results, [None])  # one warning per turn: already given

    async def test_T14_answered_but_not_clearly_clear_still_gets_the_sound_alike_check(self):
        # 12-15 13:58: "full UK licence, is that right?" → "Four." (`answered` 0.88, `misheard` 0.56)
        c = self.make(FakeDecider({"Four.": {"response": ("answered", 0.88), "clarity": ("misheard", 0.56)}}))
        c.greeting_played("I can see you've got a full UK licence, is that right?")
        c.on_prompt("Four.")
        await settle()
        self.assertEqual(self.graph.calls[0].hooks.directive, phrases.SOUND_ALIKE_CHECK)

    async def test_T14_end_call_refused_once_when_the_reply_seemed_to_answer(self):
        # 12-14 12:48: "Bye." → end_call_without_callback
        c = self.make(FakeDecider({"Bye.": {"response": ("answered", 0.9), "clarity": ("clear", 0.9)}}))
        c.greeting_played("Are you looking to buy a car, or refinance the one you have?")

        async def ends_twice(graph, state, sender, voice, hooks):
            graph.gate_results.append(await hooks.gate_tool("end_call_without_callback", {"reason": "not_interested"}))
            graph.gate_results.append(await hooks.gate_tool("end_call_without_callback", {"reason": "not_interested"}))
        self.graph.behaviours["Bye."] = ends_twice
        c.on_prompt("Bye.")
        await settle()
        self.assertIsNone(self.graph.calls[0].hooks.directive)
        refused, allowed = self.graph.gate_results
        self.assertEqual(refused.error, phrases.CHECK_BEFORE_ENDING)
        self.assertIsNone(allowed)  # the model looked again and still meant it: same turn, no extra question

    async def test_T14_goodbye_with_no_question_pending_ends_the_call(self):
        c = self.make()
        c.greeting_played("That's everything I need, thanks.")
        self.graph.behaviours["Bye."] = reply("", tool="end_call_without_callback")
        c.on_prompt("Bye.")
        await settle()
        self.assertEqual(self.graph.gate_results, [None])

    async def test_T14_unknown_confirmation_is_not_blocked(self):
        c = self.make()  # no decision model
        self.graph.behaviours["yes"] = reply("Booked.", tool="schedule_appointment")
        c.on_prompt("yes")
        await settle()
        self.assertEqual(self.graph.gate_results, [None])

    async def test_T15_sms_sent_after_agent_finishes_speaking(self):
        c = self.make()
        self.graph.behaviours["yes"] = reply("You're booked.", tool="send_sms")
        c.on_prompt("yes")
        await settle()
        self.assertTrue(self.graph.gate_results[0].success)
        self.assertEqual(self.tools_run, [])
        c.on_info("agentSpeaking", "on")
        c.on_info("agentSpeaking", "off")
        await settle()
        self.assertEqual(self.tools_run, ["send_sms"])

    async def test_T15_pending_sms_still_sent_if_caller_hangs_up(self):
        c = self.make()
        self.graph.behaviours["yes"] = reply("You're booked.", tool="send_sms")
        c.on_prompt("yes")
        await settle()
        await c.close()
        self.assertEqual(self.tools_run, ["send_sms"])

    async def test_T4_repair_ladder(self):
        c = self.make(FakeDecider({f"mumble {i}": {"clarity": ("vague", 0.9)} for i in range(5)}))
        for i in range(4):
            c.on_prompt(f"mumble {i}")
            await settle()
        directives = [call.hooks.directive for call in self.graph.calls]
        # The first is a short reply to the greeting's question, with no repair step yet (T14 sound-alike check)
        self.assertEqual(directives, [phrases.SOUND_ALIKE_CHECK, phrases.REPAIR_DIRECTIVES["readback"],
                                      phrases.REPAIR_DIRECTIVES["choices"], phrases.REPAIR_DIRECTIVES["keypad"]])
        c.on_prompt("mumble 4")
        await settle()
        self.assertEqual(self.sender.spoken[-1], phrases.HANDOFF)
        c.on_info("agentSpeaking", "off")
        await settle()
        self.assertEqual(self.sender.end_calls, [{"reason": "not_understood"}])

    async def test_T5_caller_asks_for_human(self):
        c = self.make(FakeDecider({"get me a person": {"turn_need": ("human", 0.9)}}))
        c.on_prompt("get me a person")
        await settle()
        self.assertEqual(self.sender.spoken, [phrases.HANDOFF])  # the model's reply is dropped
        self.assertEqual(self.sender.end_calls, [])  # not before the hand-off line has played
        c.on_info("agentSpeaking", "off")
        await settle()
        self.assertEqual(self.sender.end_calls, [{"reason": "caller_asked"}])

    async def test_T6_tool_opener_once_per_turn_and_never_repeated(self):
        c = self.make()
        hold = asyncio.Event()
        self.graph.behaviours["a"] = reply("", after=hold)
        c.on_prompt("a")
        await settle()
        hooks = self.graph.calls[0].hooks
        first = hooks.tool_round_opener()
        self.assertIn(first, phrases.OPENERS["tool"])
        self.assertIsNone(hooks.tool_round_opener())
        hold.set()

    async def test_T6_no_opener_before_a_tool_that_plays_its_own_line(self):
        c = self.make()
        hold = asyncio.Event()
        self.graph.behaviours["a"] = reply("", after=hold)
        c.on_prompt("a")
        await settle()
        hooks = self.graph.calls[0].hooks
        self.assertIsNone(hooks.tool_round_opener("end_call_without_callback"))
        self.assertIn(hooks.tool_round_opener("lookup_patient"), phrases.OPENERS["tool"])  # not used up
        hold.set()

    async def test_T5_no_acknowledgement_when_the_profile_has_none(self):
        c = self.make(FakeDecider({"when did I do that": {"turn_need": ("lookup", 0.95)}}), acknowledgements=False)
        c.on_prompt("when did I do that")
        await settle()
        self.assertEqual(self.sender.spoken, ["Sure."])

    async def test_T7_still_checking_once(self):
        hold = asyncio.Event()
        c = self.make(still_checking_s=0.03)
        self.graph.behaviours["book it"] = reply("One moment.", after=hold)
        c.on_prompt("book it")
        await settle()
        c.on_info("agentSpeaking", "on")  # "One moment." plays, then dead air while the turn is still working
        c.on_info("agentSpeaking", "off")
        await settle(0.12)
        hold.set()
        await settle()
        still = [s for s in self.sender.spoken if s.strip() in phrases.STILL_CHECKING]
        self.assertEqual(len(still), 1)

    async def test_T7_not_while_audio_plays_or_text_waits(self):
        # 2026-12-04 17:06 call: the reply's own preamble was still playing when the answer was ready
        hold = asyncio.Event()
        c = self.make(still_checking_s=0.03)
        self.graph.behaviours["look me up"] = reply("Let me check your information.", after=hold)
        c.on_prompt("look me up")
        await settle(0.06)  # text sent, audio not started yet: it's waiting to play, not dead air
        c.on_info("agentSpeaking", "on")
        await settle(0.06)  # audio playing
        hold.set()
        await settle()
        self.assertFalse([s for s in self.sender.spoken if s.strip() in phrases.STILL_CHECKING])

    async def test_keypad_digits_become_a_prompt(self):
        c = self.make()
        for d in "0115#":
            c.on_dtmf(d)
        await settle()
        self.assertEqual(self.graph.calls[0].text, f"{phrases.KEYPAD_PREFIX} 0115")

    async def test_T16_max_rounds_hands_off_after_speaking(self):
        c = self.make()
        hold = asyncio.Event()
        self.graph.behaviours["x"] = reply("", after=hold)
        c.on_prompt("x")
        await settle()
        self.assertEqual(self.graph.calls[0].hooks.max_rounds_reached(), phrases.HANDOFF)
        hold.set()
        await settle()
        c.on_info("agentSpeaking", "off")
        await settle()
        self.assertEqual(self.sender.end_calls, [{"reason": "max_rounds"}])

    # ── T0: the filler ──────────────────────────────────────────────────────

    async def test_T0_filler_first_as_its_own_utterance_and_not_in_history(self):
        release = asyncio.Event()
        c = self.make(FakeDecider(release=release), filler=True)
        c.on_prompt("when is my appointment")
        await settle()
        self.assertEqual(self.sender.spoken, [F[0]])  # before either model has answered
        self.assertEqual(self.sender.lasts, [True])
        release.set()
        await settle()
        self.assertEqual(self.sender.spoken, [F[0], "Sure."])
        voice = self.timeline.turns[0]
        self.assertEqual(voice.filler, F[0])  # traced
        self.assertEqual(voice.sent, ["Sure."])  # but not the turn's text
        self.assertEqual([m.content for m in self.state.messages if m.role == "assistant"], ["Sure."])

    async def test_T0_filler_is_named_to_the_model(self):
        # 12-15 13:57: "Right. Great." with only a general rule in the system prompt
        c = self.make(filler=True)
        c.on_prompt("when is my appointment")
        await settle()
        self.assertEqual(self.graph.calls[0].hooks.filler_note, phrases.FILLER_NOTE.format(filler=F[0]))

    async def test_T0_no_filler_no_note(self):
        c = self.make()
        c.on_prompt("when is my appointment")
        await settle()
        self.assertIsNone(self.graph.calls[0].hooks.filler_note)

    async def test_T0_filler_leaves_T5_alone(self):
        c = self.make(FakeDecider({"when is my appointment": {"turn_need": ("lookup", 0.95)}}), filler=True)
        c.on_prompt("when is my appointment")
        await settle()
        self.assertEqual(self.sender.spoken[0], F[0])
        self.assertIn(self.sender.spoken[1].strip(), phrases.ACKNOWLEDGEMENTS)
        self.assertEqual(self.sender.spoken[2], "Sure.")

    async def test_T0_caller_carrying_on_after_filler_still_merges(self):
        never = asyncio.Event()
        c = self.make(filler=True)
        self.graph.behaviours["I need to"] = reply("", before=never)
        c.on_prompt("I need to")
        await settle()
        c.on_interrupt("Uh")  # the caller talks over the filler
        c.on_prompt("reschedule")
        await settle()
        self.assertEqual(self.graph.calls[-1].text, "I need to reschedule")  # merged (T8), not queued (T9)
        self.assertEqual(self.users(), ["I need to reschedule"])
        self.assertEqual(self.sender.spoken, [F[0], F[1], "Sure."])  # the merged turn is a new wait

    async def test_T0_interrupt_of_filler_is_ignored(self):
        never = asyncio.Event()
        c = self.make(filler=True, interrupt_recovery_s=0.03)
        c.on_prompt("hello")
        await settle()
        self.timeline.turns[0].end("agent finished speaking")  # "Sure." has played
        self.graph.behaviours["book tuesday"] = reply("", before=never)
        c.on_prompt("book tuesday")
        await settle()
        c.on_interrupt("Uh")  # the caller talks over the filler and no prompt follows (a cough)
        await settle(0.06)
        self.assertFalse(self.graph.interrupted.is_set())  # the turn's answer isn't stopped
        self.assertEqual([m.content for m in self.state.messages if m.role == "assistant"], ["Sure."])  # untouched
        self.assertFalse(any(s.startswith(phrases.REPLAY_PREFIX) for s in self.sender.spoken))  # nothing replayed

    async def test_T0_no_filler_while_earlier_agent_audio_plays_or_waits(self):
        c = self.make(filler=True)
        c.on_prompt("hello")
        await settle()
        c.on_prompt("and friday")  # "Sure." was sent but hasn't played yet
        await settle()
        self.timeline.turns[1].end("agent finished speaking")
        c.on_info("agentSpeaking", "on")
        c.on_prompt("thanks")  # agent audio playing
        await settle()
        self.assertEqual(self.sender.spoken, [F[0], "Sure.", "Sure.", "Sure."])
        c.on_info("agentSpeaking", "off")
        self.timeline.turns[2].end("agent finished speaking")
        c.on_prompt("bye")  # the agent has finished: the caller is waiting again
        await settle()
        self.assertEqual(self.sender.spoken[-2:], [F[1], "Sure."])  # the next one in rotation

    async def test_T0_fillers_rotate_in_order(self):
        c = self.make(filler=True)
        for i in range(len(F) + 1):
            c.on_prompt(f"prompt {i}")
            await settle()
            self.timeline.turns[-1].end("agent finished speaking")  # its reply has played
        fillers = [s for s in self.sender.spoken if s != "Sure."]
        self.assertEqual(fillers, list(F) + [F[0]])  # never the same twice in a row; starts over after the last

    async def test_T0_no_filler_after_keypad_digits(self):
        c = self.make(filler=True)
        for d in "0115#":
            c.on_dtmf(d)
        await settle()
        self.assertEqual(self.sender.spoken, ["Sure."])


if __name__ == "__main__":
    unittest.main()
