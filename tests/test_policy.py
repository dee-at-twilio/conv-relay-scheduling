import unittest

from src.decision import client, policy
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

    def test_misheard_yes_does_not_confirm(self):
        d = policy.decide({"response": Answer("confirmed", 0.9), "clarity": Answer("misheard", 0.9)}, 0.8)
        self.assertIs(d.confirmed, False)

    def test_unsure_misheard_is_ignored(self):
        d = policy.decide({"response": Answer("confirmed", 0.9), "clarity": Answer("misheard", 0.6)}, 0.8)
        self.assertIsNone(d.clarity)
        self.assertTrue(d.confirmed)


class LaddersTest(unittest.TestCase):
    def test_streaks(self):
        self.assertEqual(policy.next_streak(1, "vague", "vague"), 2)
        self.assertEqual(policy.next_streak(3, "clear", "vague"), 0)
        self.assertEqual(policy.next_streak(3, None, "vague"), 3)
        self.assertEqual(policy.next_streak(3, "misheard", "vague"), 3)  # the other label is no evidence
        self.assertEqual(policy.next_streak(0, "misheard", "misheard"), 1)

    def test_repair_steps(self):
        self.assertEqual([policy.repair_step(n) for n in range(7)],
                         [None, None, "readback", "choices", "keypad", "handoff", "handoff"])

    def test_misheard_steps(self):
        self.assertEqual([policy.misheard_step(n) for n in range(5)],
                         [None, "check", "noisy", "offer_person", "offer_person"])


class WireFormatTest(unittest.TestCase):
    def test_choice_sends_descriptions(self):
        q = client._to_question(policy.CLARITY)
        self.assertEqual(list(q["criteria"]), ["clear", "vague", "misheard"])
        self.assertTrue(q["criteria"]["misheard"].startswith("Looks like a speech-recognition error"))

    def test_every_choice_label_has_a_description(self):
        for q in policy.HOT_PATH:
            if q.kind == "choice":
                self.assertEqual(len(q.descriptions), len(q.options), q.id)
                criteria = client._to_question(q)["criteria"]
                self.assertTrue(all(criteria[o] != o.replace("_", " ") for o in q.options), q.id)

    def test_choice_without_descriptions_sends_names(self):
        q = client.Question("x", "choice", "Which?", ("answer_now", "lookup"))
        self.assertEqual(client._to_question(q)["criteria"]["answer_now"], "answer now")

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
        self.assertEqual(policy.heard_part(full, "One moment. I found two times on Tues"), "I found two times on Tues")

    def test_heard_part_none(self):
        self.assertEqual(policy.heard_part("I found two times on Tuesday.", "One moment."), "")

    def test_unheard_part(self):
        full = "I found your appointment, at 10:00 AM. If you need to change it, let me know!"
        self.assertEqual(policy.unheard_part(full, "I found your appointment, at 10:00 AM.If you"),
                         "need to change it, let me know!")
        self.assertEqual(policy.unheard_part(full, ""), full)
        self.assertEqual(policy.unheard_part("Booked.", "Booked."), "")

    def test_may_be_misheard_answer(self):
        question = "Are you looking to buy a car, or refinance the one you have?"
        self.assertTrue(policy.may_be_misheard_answer(question, "Bye."))  # 12-14 12:48
        self.assertFalse(policy.may_be_misheard_answer(question, "No, I'm not interested at all, bye."))
        self.assertFalse(policy.may_be_misheard_answer("That's everything, thanks.", "Bye."))  # nothing asked

    def test_replay_restarts_cut_sentence(self):
        full = "I found two times. Tuesday at 3pm or Wednesday at 10am. Which works?"
        self.assertEqual(policy.replay_text(full, "I found two times. Tuesday at"),
                         "Tuesday at 3pm or Wednesday at 10am. Which works?")


if __name__ == "__main__":
    unittest.main()
