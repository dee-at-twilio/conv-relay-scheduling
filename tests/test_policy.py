import unittest

from src.decision import policy
from src.decision.client import Answer


class DecideTest(unittest.TestCase):
    def test_no_answers_gives_defaults(self):
        d = policy.decide(None, 0.8)
        self.assertFalse(d.available)
        self.assertFalse(d.incomplete)
        self.assertIsNone(d.opener_kind)
        self.assertIsNone(d.confirmed)

    def test_low_confidence_is_ignored(self):
        d = policy.decide({"turn_need": Answer("lookup", 0.6), "response": Answer("confirmed", 0.5)}, 0.8)
        self.assertIsNone(d.opener_kind)
        self.assertIsNone(d.confirmed)

    def test_confident_answers_map_to_actions(self):
        d = policy.decide({
            "complete": Answer(False, 0.9),
            "turn_need": Answer("availability", 0.95),
            "response": Answer("confirmed", 0.9),
        }, 0.8)
        self.assertTrue(d.incomplete)
        self.assertEqual(d.opener_kind, "availability")
        self.assertTrue(d.confirmed)

    def test_human(self):
        self.assertTrue(policy.decide({"turn_need": Answer("human", 0.9)}, 0.8).wants_human)


class LaddersTest(unittest.TestCase):
    def test_unclear_streak(self):
        self.assertEqual(policy.next_unclear_streak(1, "unclear"), 2)
        self.assertEqual(policy.next_unclear_streak(3, "answered"), 0)
        self.assertEqual(policy.next_unclear_streak(3, None), 3)
        self.assertEqual(policy.next_unclear_streak(3, "backchannel"), 3)

    def test_repair_steps(self):
        self.assertEqual([policy.repair_step(n) for n in range(7)],
                         [None, None, "readback", "choices", "keypad", "handoff", "handoff"])

    def test_silence_steps(self):
        self.assertEqual([policy.silence_step(n) for n in (1, 2, 3, 4)], ["reprompt", "nudge", "end", "end"])

    def test_pick_never_repeats(self):
        used = {"a"}
        self.assertEqual(policy.pick(("a", "b"), used), "b")
        self.assertIsNone(policy.pick(("a",), used))


class TextTest(unittest.TestCase):
    def test_last_question(self):
        self.assertEqual(policy.last_question("Hello. How can I help you today?"), "How can I help you today?")
        self.assertIsNone(policy.last_question("You're booked."))

    def test_heard_part_prefix(self):
        self.assertEqual(policy.heard_part("You're booked for Tuesday at 3pm.", "You're booked for"), "You're booked for")

    def test_heard_part_includes_earlier_text(self):
        full = "I found two times on Tuesday."
        self.assertEqual(policy.heard_part(full, "One moment. I found two times"), "I found two times")

    def test_heard_part_none(self):
        self.assertEqual(policy.heard_part("I found two times on Tuesday.", "One moment."), "")

    def test_replay_restarts_cut_sentence(self):
        full = "I found two times. Tuesday at 3pm or Wednesday at 10am. Which works?"
        self.assertEqual(policy.replay_text(full, "I found two times. Tuesday at"),
                         "Tuesday at 3pm or Wednesday at 10am. Which works?")


if __name__ == "__main__":
    unittest.main()
