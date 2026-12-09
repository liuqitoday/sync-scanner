"""Run outcomes and opt-in scheduler policy must use only final counters."""

import copy
import unittest

from sync_scanner.outcome import result_outcome, scheduler_exit


class OutcomeTests(unittest.TestCase):
    def test_outcomes_from_final_counters(self):
        cases = [
            (0, {"uploaded": 2}, "success", "info"),
            (0, {"planned": 0, "deletable": 0}, "skipped", "info"),
            (0, {"planned": 0, "deletable": 1, "deleted": 1}, "success", "info"),
            (0, {"planned": 0, "deletable": 1, "delete_skipped": 1}, "partial", "info"),
            (8, {"planned": 10, "uploaded": 3, "remaining": 7}, "partial", "info"),
            (8, {"planned": 1, "uploaded": 0, "remaining": 1}, "partial", "info"),
            (8, {"uploaded": 3, "failed": 1, "remaining": 7}, "partial", "warning"),
            (8, {"uploaded": 3, "retry_stopped": 1}, "partial", "error"),
            (8, {"retry_destination": {"state": "stopped"}}, "partial", "error"),
            (8, {"retry_destination": {"state": "waiting"}}, "partial", "warning"),
            (8, {"uploaded": 3, "delete_failed": 1}, "partial", "warning"),
            (8, {"uploaded": 3, "blocked": True}, "partial", "error"),
            (1, {"uploaded": 3, "failed": 1}, "partial", "warning"),
            (1, {"uploaded": 0, "failed": 1}, "failed", "error"),
            (1, {"passed": 3, "failed": 1}, "partial", "warning"),
            (4, {"uploaded": 3}, "failed", "error"),
            (5, {"uploaded": 3}, "failed", "error"),
        ]
        for code, destination, outcome, severity in cases:
            with self.subTest(code=code, destination=destination):
                result = {"command": "run", "exit_code": code, "destinations": {"A": destination}}
                self.assertEqual(result_outcome(result), {"outcome": outcome, "severity": severity})

    def test_recovered_or_retried_success_is_success(self):
        result = {"command": "run", "exit_code": 0, "recovered": 2,
                  "destinations": {"A": {"planned": 0, "deletable": 0, "failed": 0,
                                         "errors": ["old transient failure"], "retry_batches": 2}}}
        self.assertEqual(result_outcome(result), {"outcome": "success", "severity": "info"})

    def test_scan_errors_are_visible_even_when_budget_is_exhausted(self):
        result = {"command": "run", "exit_code": 8, "sources": {"A": {"errors": 1}},
                  "destinations": {"A": {"uploaded": 4}}}
        self.assertEqual(result_outcome(result), {"outcome": "partial", "severity": "warning"})

    def test_mixed_destinations_include_all_errors_and_successes(self):
        result = {"exit_code": 1, "destinations": {"A": {"uploaded": 2}, "B": {"failed": 1}}}
        self.assertEqual(result_outcome(result), {"outcome": "partial", "severity": "warning"})
        result["destinations"]["B"]["retry_stopped"] = 1
        self.assertEqual(result_outcome(result), {"outcome": "partial", "severity": "error"})

    def test_legacy_and_malformed_summaries(self):
        self.assertEqual(result_outcome({"status": "running"}), {})
        self.assertEqual(result_outcome({"status": []}), {})
        self.assertEqual(result_outcome({}), {})
        self.assertEqual(result_outcome({"status": "interrupted"}), {"outcome": "failed", "severity": "error"})
        self.assertEqual(result_outcome({"status": "ok", "command": "run"}),
                         {"outcome": "success", "severity": "info"})
        self.assertEqual(result_outcome({"status": "budget_exhausted", "sources": None,
                                        "destinations": {"A": {"failed": "bad", "retry_destination": []}, "B": 3}}),
                         {"outcome": "partial", "severity": "info"})

    def test_scheduler_policies_do_not_change_execution_result(self):
        cases = [(0, "info", (0, 0, 0, 0)), (8, "info", (8, 0, 0, 1)),
                 (8, "warning", (8, 0, 0, 1)), (8, "error", (8, 0, 1, 1)),
                 (1, "warning", (1, 0, 0, 1)), (1, "error", (1, 0, 1, 1)),
                 (4, "error", (4, 4, 4, 4)), (5, "error", (5, 5, 5, 5))]
        for code, severity, expected in cases:
            result = {"exit_code": code, "severity": severity,
                      "outcome": "partial" if code in (1, 8) else ("failed" if code in (4, 5) else "success")}
            before = copy.deepcopy(result)
            self.assertEqual(tuple(scheduler_exit(result, policy) for policy in ("native", "off", "failure", "issues")), expected)
            self.assertEqual(result, before)

    def test_quiet_policy_does_not_hide_top_level_failures(self):
        for code in (1, 4):
            result = {"exit_code": code, "severity": "error", "error": "interrupted or unsafe"}
            self.assertEqual(
                tuple(scheduler_exit(result, policy) for policy in ("native", "off", "failure", "issues")),
                (code, code, code, code),
            )

    def test_classification_does_not_touch_per_file_data_or_io(self):
        class Unreadable:
            def __iter__(self):
                raise AssertionError("per-file traversal")

            def __bool__(self):
                raise AssertionError("error history read")

        result = {"command": "run", "exit_code": 8, "destinations": {"A": {
            "uploaded": 1000000, "failed": 1, "files": Unreadable(), "retry_files": Unreadable(),
            "errors": Unreadable(), "sources": Unreadable()}}}
        self.assertEqual(result_outcome(result), {"outcome": "partial", "severity": "warning"})


if __name__ == "__main__":
    unittest.main()
