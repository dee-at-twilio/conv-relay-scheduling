"""The first-output gate in conversation_graph._run_turn (T1): the main model starts at once, its first output waits
for TurnHooks.first_output. The LLM stream is faked: no network."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest import mock

from src.llm.llm_service import TextToken
from src.models.session import ConversationMessage, SessionState
from src.orchestration import conversation_graph as graph


class FakeTurn:
    def __init__(self):
        self.sent = []
        self.span = SimpleNamespace(record_exception=lambda exc: None, set_status=lambda status: None)

    def message_added(self): pass
    def llm_round(self, round_num, history_len): pass
    def add_llm_ms(self, ms): pass
    def add_tools_ms(self, ms): pass

    def text_sent(self, token, last):
        if token:
            self.sent.append(token)


class FakeSender:
    async def speak(self, token, last=False, **kwargs): pass


class Hooks(graph.TurnHooks):
    def __init__(self, action=None, delay=0.0):
        self.action, self.delay, self.directive = action, delay, None

    async def first_output(self):
        await asyncio.sleep(self.delay)
        if self.action == "restart":
            self.directive, self.action = "Say it simply.", None
            return "restart"
        return self.action


class GateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []

        async def stream(messages, tools=None, interrupted=None):
            self.requests.append(messages)
            yield TextToken(content="Hello.")

        patcher = mock.patch.object(graph, "stream_completion", stream)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state = SessionState(call_sid="CA1", from_number="+1", to_number="+2")
        self.turn = FakeTurn()

    def run_turn(self, hooks):
        return asyncio.ensure_future(
            graph._run_turn(self.state, "hi", FakeSender(), asyncio.Event(), self.turn, hooks))

    async def test_first_output_waits_for_the_gate(self):
        task = self.run_turn(Hooks(delay=0.05))
        await asyncio.sleep(0.02)
        self.assertEqual(len(self.requests), 1)  # the model was asked straight away
        self.assertEqual(self.turn.sent, [])     # its answer is held until the gate opens
        await task
        self.assertEqual(self.turn.sent, ["Hello."])

    async def test_restart_reruns_the_round_with_the_directive(self):
        await self.run_turn(Hooks("restart"))
        self.assertEqual(len(self.requests), 2)
        self.assertNotIn("Say it simply.", [m["content"] for m in self.requests[0]])
        self.assertEqual(self.requests[1][-1], {"role": "system", "content": "Say it simply."})
        self.assertEqual(self.turn.sent, ["Hello."])  # the first answer was never spoken

    async def test_stop_drops_the_answer(self):
        await self.run_turn(Hooks("stop"))
        self.assertEqual(self.turn.sent, [])

    def test_turn_notes_stay_with_the_callers_words_after_a_tool_round(self):
        # 12-15 14:51: the directive after TransferToAgent's result made the model ask the licence question again
        caller = ConversationMessage(role="user", content="Four.")
        call = {"id": "c1", "type": "function", "function": {"name": "TransferToAgent", "arguments": "{}"}}
        self.state.messages.extend([
            ConversationMessage(role="assistant", content="Is that right?"), caller,
            ConversationMessage(role="assistant", content=json.dumps({"tool_calls": [call]})),
            ConversationMessage(role="tool", content="ok", tool_call_id="c1", tool_name="TransferToAgent"),
        ])
        caller = self.state.messages[1]  # the stored object: notes are placed by identity
        messages = graph._build_messages(self.state, "cut off", before=caller, after=("filler", None, "directive"))
        self.assertEqual([(m["role"], m["content"]) for m in messages[1:5]], [
            ("assistant", "Is that right?"), ("system", "cut off"), ("user", "Four."), ("system", "filler"),
        ])
        self.assertEqual(messages[5], {"role": "system", "content": "directive"})
        self.assertEqual(messages[-1], {"role": "tool", "tool_call_id": "c1", "content": "ok"})


if __name__ == "__main__":
    unittest.main()
