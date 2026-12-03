#!/usr/bin/env python3
"""Strict accounting of a ``unittest`` run from its log.

Why not ``grep skipped|FAILED|Error``: those words appear in the *names* of passing tests (``test_..._cannot_be_skipped...``,
``test_..._error_...``) and in output that servers and subprocesses write after the run, so a grep fails correct runs and says nothing about
the real outcome. unittest states the outcome itself, in a fixed form, on the lines after the last ``Ran N tests in S`` line:

    Ran 465 tests in 251.808s

    OK                                  <- the only accepted outcome
    OK (skipped=2)                      <- rejected: a required test did not run
    FAILED (failures=1, errors=2)       <- rejected

Accepted only when ALL hold: the process exit status is 0; a ``Ran`` summary exists; the line after it is exactly ``OK`` (any parenthetical,
skipped or expected-failure or unexpected-success, is rejected because every dependency is required in CI); at least ``--min-tests`` ran
(a discovery or import problem that silently runs a handful of tests must fail). Anything printed after the outcome line is ignored.
"""
import argparse
import re
import sys

SUMMARY = re.compile(r"^Ran (\d+) tests? in [0-9.]+s$")
OUTCOME = re.compile(r"^(OK|FAILED)(?: \((.*)\))?$")


def parse(text):
    """Return ``(ran, outcome, detail)`` for the last summary in ``text``; ``ran`` is None when there is no summary."""
    lines = [line.rstrip("\r\n") for line in text.splitlines()]
    last = None
    for index, line in enumerate(lines):
        match = SUMMARY.match(line.strip())
        if match:
            last = (index, int(match.group(1)))
    if last is None:
        return None, None, None
    for line in lines[last[0] + 1:]:
        if not line.strip():
            continue
        match = OUTCOME.match(line.strip())
        return (last[1], match.group(1), match.group(2) or "") if match else (last[1], None, line.strip()[:80])
    return last[1], None, ""


def check(text, *, min_tests=0, exit_code=0):
    """``(ok, message)``. ``message`` always states what was counted, so a failing job explains itself."""
    ran, outcome, detail = parse(text)
    facts = f"ran={ran} outcome={outcome} detail={detail!r} exit_code={exit_code} min_tests={min_tests}"
    if exit_code != 0:
        return False, f"the test process exited with status {exit_code} ({facts})"
    if ran is None:
        return False, f"no 'Ran N tests' summary found, so the run did not complete ({facts})"
    if outcome != "OK":
        return False, f"unittest did not report OK ({facts})"
    if detail:
        return False, f"unittest reported OK with '{detail}'; skipped, expected-failure and unexpected-success results are not accepted ({facts})"
    if ran < max(min_tests, 1):
        return False, f"only {ran} tests ran, fewer than the required {max(min_tests, 1)}; discovery or import may have failed ({facts})"
    return True, f"{ran} tests ran, all passed, none skipped ({facts})"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("log")
    parser.add_argument("--min-tests", type=int, default=0)
    parser.add_argument("--exit-code", type=int, default=0, help="exit status of the test process (use ${PIPESTATUS[0]} behind a pipe)")
    args = parser.parse_args(argv)
    with open(args.log, encoding="utf-8", errors="replace") as handle:
        ok, message = check(handle.read(), min_tests=args.min_tests, exit_code=args.exit_code)
    print(("unittest accounting OK: " if ok else "unittest accounting FAILED: ") + message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
