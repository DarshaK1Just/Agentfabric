"""Run the offline runtime-backed paired evaluation and retain its journals."""

import argparse
import json
from pathlib import Path

from agentfabric.runtime_evaluation import evaluate_runtime


# Hand-authored expected quotients are independent of both workflow executions.
FIXTURE = {"schema_version": 1, "cases": [
    {"id": "dev", "split": "development", "input": [8, 4], "expected": 2},
    {"id": "equal", "split": "heldout", "input": [4, 4], "expected": 1},
    {"id": "unequal", "split": "heldout", "input": [7, 2], "expected": 3},
    {"id": "zero", "split": "heldout", "input": [0, 5], "expected": 0},
]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=17)
    args = parser.parse_args()
    trace = evaluate_runtime(FIXTURE, baseline="forward", candidate="reverse",
                             seed=args.seed, directory=args.work_dir)
    print(json.dumps(trace, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
