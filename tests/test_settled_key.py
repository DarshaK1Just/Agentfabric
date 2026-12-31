"""The Go service must derive the same key as Settle. settled/debt/debt_test.go holds the same values."""

from pathlib import Path
import re
import tempfile
import unittest

from agentfabric.settle import Settler


class KeyTests(unittest.TestCase):
    def test_go_and_python_agree(self):
        source = (Path(__file__).resolve().parent.parent / "settled/debt/debt_test.go").read_text(encoding="utf-8")
        expected = re.findall(r'"([0-9a-f]{64})"', source)
        with tempfile.TemporaryDirectory() as folder:
            settler = Settler(Path(folder) / "debts.db", namespace="default")
            self.assertEqual([settler.key("refund:A17"), settler.key('é<&>"\\\n\t\x7f\x01😀')], expected)


if __name__ == "__main__":
    unittest.main()
