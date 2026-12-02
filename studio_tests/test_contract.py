"""The committed OpenAPI document is the cross-repository contract; it must match the code."""

import json
import tempfile
import unittest
from pathlib import Path

from .helpers import HAVE_STUDIO, ROOT, studio_required

if HAVE_STUDIO:
    from agentfabric.studio.api import create_app
    from agentfabric.studio.config import Settings


@studio_required
class ContractTests(unittest.TestCase):
    def test_committed_openapi_matches_the_running_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            live = create_app(Settings(data_dir=Path(tmp))).openapi()
        committed = json.loads((ROOT / "docs" / "openapi.json").read_text())
        self.assertEqual(live, committed, "docs/openapi.json is stale: run `make openapi` and commit it")

    def test_every_documented_operation_has_a_typed_success_response(self):
        committed = json.loads((ROOT / "docs" / "openapi.json").read_text())
        untyped = []
        for path, ops in committed["paths"].items():
            for method, op in ops.items():
                for code, resp in op["responses"].items():
                    if code.startswith("2") and code != "204" and "content" in resp:
                        for media, description in resp["content"].items():
                            schema = description.get("schema", {})
                            if schema == {}:
                                untyped.append(f"{method.upper()} {path} ({media})")
                            if media == "application/octet-stream":
                                self.assertEqual(schema, {"type": "string", "format": "binary"})
        self.assertEqual(untyped, [], "responses without a schema weaken the contract")


if __name__ == "__main__":
    unittest.main()
