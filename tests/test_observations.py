import unittest

from experiments.observations import Outcome, candidate, compare, original


class ObservationTests(unittest.TestCase):
    def test_finite_domain_and_nonrepresentative_sample(self):
        self.assertEqual(compare(), {
            "value": 0, "value_carry": 16384, "value_writes": 256,
            "all_outputs": 16639, "stack_vs_original": 0, "small_sample": 0,
        })

    def test_flags_only(self):
        self.assertEqual(original(1, 128), Outcome(1, 1, 0))
        self.assertEqual(candidate(1, 128), Outcome(1, 0, 0))

    def test_effects_only(self):
        self.assertEqual(original(0, 0), Outcome(0, 0, 1))
        self.assertEqual(candidate(0, 0), Outcome(0, 0, 0))

    def test_both_changes(self):
        self.assertEqual(original(0, 128), Outcome(0, 1, 1))
        self.assertEqual(candidate(0, 128), Outcome(0, 0, 0))
