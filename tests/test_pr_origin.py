"""tools/pr-origin.py finds the session that created a PR from transcripts on disk (Windows paths)."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

SCRIPT = pathlib.Path(__file__).parent.parent / "tools" / "pr-origin.py"
URL = "https://github.com/jewzaam/demo/pull/{}"


@unittest.skipUnless(os.name == "nt", "pr-origin.py builds Windows paths")
class Origin(unittest.TestCase):
    def origin(self, mentioned, asked):
        with tempfile.TemporaryDirectory() as home:
            proj = pathlib.Path(home, ".claude", "projects", "p")
            proj.mkdir(parents=True)
            line = json.dumps({"timestamp": "2026-01-01T00:00:00Z", "text": "opened " + URL.format(mentioned)})
            (proj / "sess-a.jsonl").write_text(line + "\n", encoding="utf-8")
            env = dict(os.environ, USERPROFILE=home, HOME=home, AUTOREVIEW_SOURCE_ROOT=home, AUTOREVIEW_LEGACY_STATE=home, LOCALAPPDATA=home)
            out = subprocess.run([sys.executable, "-I", str(SCRIPT), URL.format(asked)], env=env, check=True, capture_output=True, text=True, timeout=60)
            return json.loads(out.stdout)["session"]

    def test_same_pr_matches(self):
        self.assertEqual(self.origin(12, 12), "sess-a")

    def test_number_prefix_does_not_match(self):
        self.assertIsNone(self.origin(123, 12))


if __name__ == "__main__":
    unittest.main()
