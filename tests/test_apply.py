"""tools/pr-autoreview-apply.py decides which findings are dropped: a removal needs evidence, or a real duplicate."""
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).parent.parent / "tools" / "pr-autoreview-apply.py"


def run(verdicts, raw=None):
    with tempfile.TemporaryDirectory() as d:
        d = pathlib.Path(d)
        findings = [{"content_hash": h, "id": h, "title": h, "severity": "important", "locations": [{"path": "a.py", "line": "1"}]} for h in ("h1", "h2")]
        (d / "f.json").write_text(json.dumps({"findings": findings}), encoding="utf-8")
        (d / "adj.json").write_text(raw if raw is not None else json.dumps({"verdicts": verdicts}), encoding="utf-8")
        subprocess.run([sys.executable, "-I", str(SCRIPT), str(d), str(d / "f.json"), "base", str(d / "adj.json"), "-", str(d / "rep.json")],
                       check=True, capture_output=True, text=True, timeout=60)
        kept = [f["content_hash"] for f in json.loads((d / "f.json").read_text(encoding="utf-8"))["findings"]]
        return kept, json.loads((d / "rep.json").read_text(encoding="utf-8"))


class Apply(unittest.TestCase):
    def test_duplicate_of_another_finding_is_removed(self):
        kept, rep = run([{"content_hash": "h2", "verdict": "remove", "reason": "duplicate of h1"}])
        self.assertEqual(kept, ["h1"])
        self.assertEqual(rep["verify"], "PASS")

    def test_removal_without_evidence_is_kept(self):
        kept, rep = run([{"content_hash": "h2", "verdict": "remove", "reason": "looks fine"}])
        self.assertEqual(kept, ["h1", "h2"])
        self.assertEqual(len(rep["evidence_failed"]), 1)

    def test_duplicate_of_itself_is_kept(self):
        kept, _ = run([{"content_hash": "h2", "verdict": "remove", "reason": "duplicate of h2"}])
        self.assertEqual(kept, ["h1", "h2"])

    def test_text_after_the_verdict_json_is_ignored(self):
        # live failure: a 68-char one-line verdict file, then more lines -> "Extra data: line 2 column 1 (char 69)"
        raw = '{"base": "' + "a" * 40 + '", "verdicts": []}' + chr(10) + "No critical or important findings." + chr(10)
        kept, rep = run([], raw=raw)
        self.assertEqual(kept, ["h1", "h2"])
        self.assertEqual(rep["verify"], "PASS")

    def test_verdict_file_without_json_still_fails(self):
        with self.assertRaises(subprocess.CalledProcessError):
            run([], raw="no findings" + chr(10))



if __name__ == "__main__":
    unittest.main()
