# Contributing

1. Open an issue first for anything larger than a small fix.
2. Python 3.11+ on Linux. The core stays standard-library only.
3. Run `make verify` (and `make studio-test` if you touch Studio; for `settled/`, `go test ./...`).
4. A bug fix comes with a test that fails without it.
5. Numbers in docs must come from a run you can reproduce. State the limits.
