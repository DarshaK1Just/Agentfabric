# External Go binary contract gate

These are the same author cross-process assertions previously colocated under
studio_tests; they are a separate cross-repository gate because the standalone
Go source/binary is not published in this backend. Moving the suite does not
close or waive the external gate. Normal backend CI cannot claim Go acceptance.
No independent acceptance probe has been modified.

Run with AF_GO_BINARY pointing to the immutable corrective runner build and
AF_SANDBOX_IMAGE set to a real immutable Docker image ID:

```
AGENTFABRIC_STUDIO_TEST_BACKEND=sqlite .venv/bin/python -m unittest discover -s integration/go_runner_tests -t . -v
AGENTFABRIC_STUDIO_TEST_BACKEND=postgres .venv/bin/python -m unittest discover -s integration/go_runner_tests -t . -v
```

The PostgreSQL variant also requires AGENTFABRIC_TEST_DATABASE_URL to a dedicated
disposable instance. Missing prerequisites are explicitly skipped and do not pass
this gate. Release verification must inspect the exit code AND require zero skips.
The customer assertion is also run unchanged with the native Python sandbox in
studio_tests, and via authenticated desktop/mobile browser tests in Studio.
