"""Every agent profile's greeting stays short and hands the turn over with one question."""
import unittest

from src.profiles import PROFILES


class GreetingTest(unittest.TestCase):
    def test_greetings_are_short_with_one_question(self):
        # 12-14 12:06: a 12 s greeting, and the caller's first words were "Why are you calling me?"
        for name, profile in PROFILES.items():
            with self.subTest(profile=name):
                self.assertLessEqual(len(profile.greeting.split()), 25)
                self.assertEqual(profile.greeting.count("?"), 1)
                self.assertTrue(profile.greeting.endswith("?"))


if __name__ == "__main__":
    unittest.main()
