"""tools/fix-review-labels.sh parses, and its colour table matches the orchestrator's."""
import pathlib
import shutil
import subprocess
import unittest

from orchestrator.github import STATE_COLORS, STATE_PREFIX

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / "tools" / "fix-review-labels.sh"


class Script(unittest.TestCase):
    def test_state_colours_match_the_orchestrator(self):
        text = SCRIPT.read_text(encoding="utf-8")
        for state, color in STATE_COLORS.items():
            self.assertIn(f'"{STATE_PREFIX}{state}|{color}|', text)

    @unittest.skipUnless(shutil.which("bash"), "no bash")
    def test_bash_syntax(self):
        subprocess.run(["bash", "-n", str(SCRIPT)], check=True, timeout=30)


if __name__ == "__main__":
    unittest.main()
