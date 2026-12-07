"""The CI test-accounting guard must fail real failures and skips and must not fail correct runs because of words in test names."""
import importlib.util
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("check_unittest_result", Path(__file__).resolve().parents[1] / "scripts" / "check_unittest_result.py")
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)

GOOD_TAIL = "\n----------------------------------------------------------------------\nRan 465 tests in 251.808s\n\nOK\n"


def log(body, tail=GOOD_TAIL):
    return body + tail


class CheckUnittestResultTests(unittest.TestCase):
    def test_passing_test_names_containing_skipped_or_error_do_not_fail_a_correct_run(self):
        # the exact false positive seen in CI run 47089619375
        names = ("test_levels_cannot_be_skipped_and_l3_must_be_read_only (m.C.t) ... ok\n"
                 "test_error_codes_are_stable (m.C.t) ... ok\ntest_FAILED_login_is_counted (m.C.t) ... ok\n")
        ok, message = checker.check(log(names), min_tests=400)
        self.assertTrue(ok, message)
        self.assertIn("465 tests ran", message)

    def test_a_skip_is_rejected_even_though_unittest_calls_the_run_ok(self):
        ok, message = checker.check(log("", "\nRan 465 tests in 9.1s\n\nOK (skipped=2)\n"), min_tests=400)
        self.assertFalse(ok)
        self.assertIn("skipped=2", message)

    def test_expected_failures_and_unexpected_successes_are_rejected_too(self):
        for detail in ("expected failures=1", "unexpected successes=1"):
            ok, _ = checker.check(log("", f"\nRan 465 tests in 9.1s\n\nOK ({detail})\n"), min_tests=400)
            self.assertFalse(ok, detail)

    def test_failures_and_errors_are_rejected_with_their_counts(self):
        ok, message = checker.check(log("", "\nRan 465 tests in 9.1s\n\nFAILED (failures=1, errors=2)\n"), min_tests=400)
        self.assertFalse(ok)
        self.assertIn("failures=1, errors=2", message)

    def test_a_nonzero_exit_status_fails_even_if_the_log_looks_fine(self):
        ok, message = checker.check(log(""), min_tests=400, exit_code=1)
        self.assertFalse(ok)
        self.assertIn("status 1", message)

    def test_a_missing_summary_means_the_run_did_not_complete(self):
        ok, message = checker.check("test_a (m.C.t) ... ok\nTraceback (most recent call last):\n", min_tests=1)
        self.assertFalse(ok)
        self.assertIn("no 'Ran N tests'", message)

    def test_too_few_tests_is_a_failure_so_a_discovery_problem_cannot_pass(self):
        ok, message = checker.check(log("", "\nRan 12 tests in 0.5s\n\nOK\n"), min_tests=400)
        self.assertFalse(ok)
        self.assertIn("fewer than the required 400", message)
        ok, _ = checker.check(log("", "\nRan 0 tests in 0.0s\n\nOK\n"))
        self.assertFalse(ok, "zero tests never passes")

    def test_output_written_after_the_outcome_line_is_ignored(self):
        trailer = '{"key_id": "key_abc", "permissions": ["approve"]}\n127.0.0.1 - - "GET /x HTTP/1.1" 200 - Error skipped FAILED\n'
        ok, message = checker.check(log("", GOOD_TAIL + trailer), min_tests=400)
        self.assertTrue(ok, message)

    def test_the_last_summary_is_the_one_that_counts_and_singular_test_is_parsed(self):
        text = "Ran 3 tests in 0.1s\n\nFAILED (failures=1)\n" + GOOD_TAIL
        self.assertTrue(checker.check(text, min_tests=400)[0])
        self.assertEqual(checker.parse("Ran 1 test in 0.1s\n\nOK\n"), (1, "OK", ""))

    def test_main_reads_a_log_file_and_returns_the_exit_code(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            good, bad = Path(tmp, "good.log"), Path(tmp, "bad.log")
            good.write_text(log("test_cannot_be_skipped (m.C.t) ... ok\n"))
            bad.write_text(log("", "\nRan 465 tests in 9.1s\n\nOK (skipped=1)\n"))
            self.assertEqual(checker.main([str(good), "--min-tests", "400"]), 0)
            self.assertEqual(checker.main([str(bad), "--min-tests", "400"]), 1)
            self.assertEqual(checker.main([str(good), "--exit-code", "2"]), 1)


if __name__ == "__main__":
    unittest.main()
