"""The agent-config scrub is the trust boundary for untrusted PR checkouts: one list of names, nested files removed, .git left alone."""
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).parent.parent
LIB = ROOT / "tools" / "git-lib.ps1"
POWERSHELL = shutil.which("powershell")


def ps_names():
    m = re.search(r"AgentConfigNames = (.+)", LIB.read_text(encoding="utf-8"))
    return set(re.findall(r"'([^']+)'", m.group(1)))


def sh_names():
    lines = (ROOT / "sandbox" / "recipe.sh").read_text(encoding="utf-8").splitlines()
    return set(re.findall(r"-name (\S+)", next(ln for ln in lines if "-prune" in ln)))


class Scrub(unittest.TestCase):
    def test_host_and_sandbox_lists_match(self):
        self.assertEqual(ps_names(), sh_names())

    def test_orchestrator_list_matches(self):
        import sys
        sys.path.insert(0, str(ROOT))
        from orchestrator.clone import AGENT_CONFIG_NAMES
        self.assertEqual(set(AGENT_CONFIG_NAMES), ps_names())
        self.assertEqual(set(AGENT_CONFIG_NAMES), sh_names())

    @unittest.skipUnless(POWERSHELL, "needs Windows PowerShell")
    def test_nested_config_removed_git_kept(self):
        with tempfile.TemporaryDirectory() as d:
            d = pathlib.Path(d)
            for rel in ("CLAUDE.md", "CLAUDE.local.md", "sub/AGENTS.md", "sub/.claude/settings.json", ".cursor/rules", ".claude.json", "keep.txt", ".git/CLAUDE.md"):
                (d / rel).parent.mkdir(parents=True, exist_ok=True)
                (d / rel).write_text("x", encoding="utf-8")
            subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", f". '{LIB}'; Clear-UntrustedAgentConfig '{d}'"],
                           check=True, capture_output=True, text=True, timeout=120)
            left = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
            self.assertEqual(left, [".git/CLAUDE.md", "keep.txt"])


if __name__ == "__main__":
    unittest.main()
