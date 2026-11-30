"""Pure RunBudget arithmetic tests."""

import unittest

from sync_scanner.config import DEFAULT_GENERAL
from sync_scanner.run_budget import RunBudget


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now


class RunBudgetTests(unittest.TestCase):
    def test_global_and_destination_byte_limits_use_the_lower_value(self):
        budget = RunBudget(dict(DEFAULT_GENERAL, max_transfer="10B", max_duration="1h"), None, None, 0, 1000, Clock())
        budget.start_destination({"max_transfer": "4B"})
        budget.charge(3)
        self.assertEqual(budget.available(), 1)
        budget.charge(1)
        self.assertEqual(budget.available(), 0)

    def test_destination_reset_and_duration_deadlines(self):
        clock = Clock()
        budget = RunBudget(dict(DEFAULT_GENERAL, max_transfer="10B", max_duration="100s"), None, None, 0, 30, clock)
        budget.start_destination({})
        clock.now = 20
        self.assertEqual(budget.remaining(), 10)
        budget.start_destination({"max_duration": "3s"})
        self.assertEqual(budget.remaining(), 3)
        clock.now = 24
        self.assertEqual(budget.remaining(), -1)


if __name__ == "__main__":
    unittest.main()
