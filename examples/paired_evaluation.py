"""Run the S04 synthetic negative control offline."""

import argparse
import json

from agentfabric.paired_evaluation import evaluate


def sign(value, seed):
    return (value > 0) - (value < 0)


def positive_only(value, seed):
    return int(value > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=17)
    args = parser.parse_args()
    fixture = {"schema_version": 1, "cases": [
        {"id": "dev", "split": "development", "input": 2, "expected": 1},
        {"id": "minus", "split": "heldout", "input": -3, "expected": -1},
        {"id": "zero", "split": "heldout", "input": 0, "expected": 0},
        {"id": "plus", "split": "heldout", "input": 5, "expected": 1},
    ]}
    print(json.dumps(evaluate(fixture, sign, positive_only, seed=args.seed),
                     indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
