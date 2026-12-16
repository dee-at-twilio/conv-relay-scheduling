"""TurnTimeline routing of Twilio's tokensPlayed events. No tracer is configured, so spans are no-ops."""
import unittest

from src.twilio.turn_timeline import TurnTimeline


class FillerTokensTest(unittest.TestCase):
    def test_filler_word_inside_the_reply_doesnt_finish_the_turn(self):
        # 12-15 14:51: filler "Right." matched the last word of "…is that right?" and the turn ended 5 s early
        timeline = TurnTimeline("CA1")
        turn = timeline.start_turn("Yes.")
        turn.filler_sent("Right.")
        timeline.on_info("agentSpeaking", "on")
        turn.text_sent("I can see you've got a full UK driving licence, is that right?", True)
        turn.processing_finished(0)
        timeline.on_info("tokensPlayed", "Right.")
        self.assertIsNone(turn._finish_ns)
        timeline.on_info("tokensPlayed", "I can see you've got a full UK driving licence, ")
        timeline.on_info("tokensPlayed", "is that right?")
        self.assertIsNotNone(turn._finish_ns)


if __name__ == "__main__":
    unittest.main()
