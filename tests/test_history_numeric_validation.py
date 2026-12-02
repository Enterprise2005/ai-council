import unittest
from core.history import _usage_tokens, _stage_totals

class HistoryNumericTests(unittest.TestCase):
    def test_invalid_usage_is_unknown_instead_of_negative_or_boolean(self):
        for usage in [dict(total_tokens=-10), dict(total_tokens=True), dict(input_tokens=-1, output_tokens=2), dict(input_tokens=True, output_tokens=2)]:
            with self.subTest(usage=usage): self.assertIsNone(_usage_tokens(usage))
    def test_invalid_duration_is_unknown(self):
        for seconds in [-1, True, float('nan'), float('inf')]:
            with self.subTest(seconds=seconds):
                duration, tokens = _stage_totals(dict(one=dict(exitCode=0, durationSeconds=seconds, usage=dict(total_tokens=3))))
                self.assertIsNone(duration)
                self.assertEqual(tokens, 3)
    def test_valid_zero_and_positive_counts_remain_supported(self):
        self.assertEqual(_usage_tokens(dict(total_tokens=0)), 0)
        self.assertEqual(_usage_tokens(dict(input_tokens=2, output_tokens=3)), 5)

    def test_overflowing_duration_remains_a_corrupt_record(self):
        with self.assertRaises(ValueError):
            _stage_totals(dict(one=dict(exitCode=0, durationSeconds=10**400)))

    def test_finite_individual_durations_do_not_produce_infinite_total(self):
        stage = dict(exitCode=0, durationSeconds=1e308)
        self.assertIsNone(_stage_totals(dict(one=stage, two=stage))[0])
