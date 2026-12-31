"""A jewzaam-reviews issue saying the local model backend was not used is read from the findings file (cut, capped); nothing else is."""
import json
import tempfile
import unittest
from pathlib import Path

from orchestrator.outputs import local_fallbacks


class LocalFallbacks(unittest.TestCase):
    def write(self, doc):
        d = tempfile.mkdtemp()
        p = Path(d) / "Findings-review-pr-1.json"
        p.write_text(doc if isinstance(doc, str) else json.dumps(doc), encoding="utf-8")
        return p

    def test_only_local_fallback_messages(self):
        doc = {"findings": [], "issues": [
            {"kind": "tool_unavailable", "message": "lens-selector: local backend not used, ran on Claude: probe failed: URLError: timed out"},
            {"kind": "tool_unavailable", "message": "some other tool missing"},
            {"kind": "x", "message": 3}, "junk"]}
        self.assertEqual(local_fallbacks(self.write(doc)), ["lens-selector: local backend not used, ran on Claude: probe failed: URLError: timed out"])

    def test_cut_and_capped(self):
        doc = {"issues": [{"message": "local backend not used " + "x" * 500}] * 9}
        out = local_fallbacks(self.write(doc))
        self.assertEqual((len(out), {len(m) for m in out}), (5, {200}))

    def test_unreadable_or_absent_is_empty(self):
        self.assertEqual(local_fallbacks(self.write("{not json")), [])
        self.assertEqual(local_fallbacks(self.write({"findings": []})), [])
        self.assertEqual(local_fallbacks(self.write([])), [])
        self.assertEqual(local_fallbacks(Path(tempfile.mkdtemp()) / "missing.json"), [])


if __name__ == "__main__":
    unittest.main()
