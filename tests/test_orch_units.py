import os
import pathlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest

import orch_fakes as F
from orchestrator import clone, outputs
from orchestrator.errors import REASONS, STEPS, StepError
from orchestrator.scan import Scanner, tail_lines

ROOT = F.ROOT


class TempCase(unittest.TestCase):
    def tmp(self):
        d = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        return d


class ClosedSet(unittest.TestCase):
    def test_reasons_exactly_the_design_set(self):  # (c)
        design = (ROOT / "docs" / "design-k3s-orchestrator.md").read_text(encoding="utf-8")
        line = next(ln for ln in design.splitlines() if ln.startswith("`clone_failed`"))
        self.assertEqual(tuple(re.findall(r"`(\w+)`", line)), REASONS)
        steps = re.search(r"`step` \(([^)]*)\)", design).group(1)
        self.assertEqual(tuple(re.findall(r"\b[a-z]+\b", steps)), STEPS)

    def test_every_raise_in_the_package_uses_members(self):  # (c)
        seen = 0
        for p in (ROOT / "orchestrator").glob("*.py"):
            for step, reason in re.findall(r'StepError\(\s*"(\w+)",\s*"(\w+)"', p.read_text(encoding="utf-8")):
                seen += 1
                self.assertIn(step, STEPS, p.name)
                self.assertIn(reason, REASONS, p.name)
        self.assertGreater(seen, 30)

    def test_non_member_is_refused(self):
        with self.assertRaises(ValueError):
            StepError("clone", "because")
        with self.assertRaises(ValueError):
            StepError("nope", "other")


class Extraction(TempCase):
    def extract(self, raw, cap=10_000_000):
        return outputs.extract(raw, self.tmp() / "out", cap)

    def reason(self, raw, cap=10_000_000):
        with self.assertRaises(StepError) as cm:
            self.extract(raw, cap)
        return cm.exception.reason

    def test_good_archive_keeps_only_expected_files(self):
        raw = F.make_tar({**F.GOOD_FILES, "junk.bin": "zzz", "sub/Findings-review-x.json": "{}"})
        d = self.tmp() / "out"
        names = outputs.extract(raw, d, 10_000_000)
        self.assertEqual(names, sorted(F.GOOD_FILES))
        self.assertEqual(sorted(p.name for p in d.rglob("*") if p.is_file()), sorted(F.GOOD_FILES))

    def test_symlink_refused(self):  # (d)
        ti = tarfile.TarInfo("link")
        ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
        self.assertEqual(self.reason(F.make_tar(F.GOOD_FILES, [(ti, None)])), "outputs_invalid")

    def test_hardlink_and_device_refused(self):  # (d)
        hl = tarfile.TarInfo("h")
        hl.type, hl.linkname = tarfile.LNKTYPE, "03-apply.json"
        dev = tarfile.TarInfo("d")
        dev.type = tarfile.CHRTYPE
        self.assertEqual(self.reason(F.make_tar({}, [(hl, None)])), "outputs_invalid")
        self.assertEqual(self.reason(F.make_tar({}, [(dev, None)])), "outputs_invalid")

    def test_dotdot_member_refused(self):  # (d)
        self.assertEqual(self.reason(F.make_tar({"../evil.json": "x"})), "outputs_invalid")
        self.assertEqual(self.reason(F.make_tar({"a/../../evil": "x"})), "outputs_invalid")

    def test_absolute_member_refused(self):  # (d)
        self.assertEqual(self.reason(F.make_tar({"/etc/evil": "x"})), "outputs_invalid")

    def test_over_cap_refused(self):  # (d)
        self.assertEqual(self.reason(F.make_tar({"Findings-review-a.md": "x" * 5000}), cap=1000), "outputs_over_cap")

    def test_not_a_tar(self):
        self.assertEqual(self.reason(b"definitely not a tar" * 100), "outputs_invalid")

    def test_dot_slash_prefix_ok(self):
        d = self.tmp() / "out"
        self.assertEqual(outputs.extract(F.make_tar({"./03-apply.json": '{"verify": "PASS"}'}), d, 1000), ["03-apply.json"])

    def test_validate_shapes(self):
        def check(files):
            d = self.tmp() / "o"
            outputs.extract(F.make_tar(files), d, 10_000_000)
            return outputs.validate(d, 7)
        self.assertEqual(check(F.GOOD_FILES)[1], {"critical": 1})
        for files, reason in (
            ({**F.GOOD_FILES, "03-apply.json": '{"verify": "FAIL"}'}, "outputs_invalid"),
            ({k: v for k, v in F.GOOD_FILES.items() if k != "03-apply.json"}, "outputs_missing"),
            ({k: v for k, v in F.GOOD_FILES.items() if not k.endswith(".json") or k == "03-apply.json"}, "outputs_missing"),
            ({**F.GOOD_FILES, "Findings-review-pr-7.json": "{nope"}, "outputs_invalid"),
            ({**F.GOOD_FILES, "Findings-review-pr-7.json": '{"findings": [{"id": "C0"}]}'}, "outputs_invalid"),
            ({**F.GOOD_FILES, "Findings-review-pr-7.json": '{"findings": 3}'}, "outputs_invalid"),
            ({k: v for k, v in F.GOOD_FILES.items() if k != "Findings-review-pr-7.md"}, "outputs_missing"),
        ):
            with self.assertRaises(StepError) as cm:
                check(files)
            self.assertEqual(cm.exception.reason, reason, list(files))


class CloneChecks(TempCase):
    def test_credential_check_fires_on_planted_token(self):  # (f)
        d = self.tmp() / ".git"
        d.mkdir()
        (d / "config").write_text(f"[remote \"origin\"]\n\turl = https://x:{F.TOKEN}@github.com/o/r.git\n")
        with self.assertRaises(StepError) as cm:
            clone.check_no_credentials(d, F.TOKEN, Scanner([F.TOKEN]))
        self.assertEqual((cm.exception.step, cm.exception.reason), ("clone", "credential_in_tree"))
        self.assertNotIn(F.TOKEN, str(cm.exception))

    def test_credential_check_fires_on_extraheader_and_url_userinfo(self):
        for text in ("[http]\n\textraheader = AUTHORIZATION: basic abc\n", "[remote \"o\"]\n\turl = https://user:pw@github.com/o/r\n"):
            d = self.tmp() / ".git"
            d.mkdir()
            (d / "config").write_text(text)
            with self.assertRaises(StepError):
                clone.check_no_credentials(d, F.TOKEN, Scanner([F.TOKEN]))

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_fresh_git_init_is_clean(self):
        d = self.tmp()
        subprocess.run(["git", "init", "-q", str(d)], check=True, timeout=60, capture_output=True)
        subprocess.run(["git", "-C", str(d), "remote", "add", "origin", "https://github.com/o/r.git"], check=True, timeout=60, capture_output=True)
        clone.check_no_credentials(d / ".git", F.TOKEN, Scanner([F.TOKEN]))

    def test_git_env_carries_token_only_in_environment(self):
        env = clone.git_env(F.TOKEN)
        self.assertIn(F.b64("x-access-token:" + F.TOKEN), env["GIT_CONFIG_VALUE_0"])
        self.assertNotIn("GITHUB_TOKEN", env)

    def test_strip_removes_nested_config_and_keeps_git(self):
        d = self.tmp()
        for rel in ("CLAUDE.md", "CLAUDE.local.md", "sub/AGENTS.md", "sub/.claude/settings.json", ".cursor/rules", ".claude.json",
                    ".mcp.json", ".agents/x", "keep.txt", ".git/CLAUDE.md", "deep/a/b/.codex/c", "copilot-instructions.md", ".codex-plugin/p"):
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text("x")
        self.assertGreaterEqual(clone.strip_agent_config(d), 10)
        left = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
        self.assertEqual(left, [".git/CLAUDE.md", "keep.txt"])

    def test_strip_failure_is_typed(self):
        d = self.tmp()
        (d / "CLAUDE.md").write_text("x")
        orig = clone._rm
        clone._rm = lambda p: (_ for _ in ()).throw(PermissionError("no"))
        self.addCleanup(setattr, clone, "_rm", orig)
        with self.assertRaises(StepError) as cm:
            clone.strip_agent_config(d)
        self.assertEqual((cm.exception.step, cm.exception.reason), ("strip", "agent_config_strip_failed"))

    @unittest.skipUnless(hasattr(os, "symlink") and os.name != "nt", "needs symlinks")
    def test_strip_unlinks_symlinked_config_without_following(self):
        d, outside = self.tmp(), self.tmp()
        (outside / "secret.txt").write_text("keep me")
        os.symlink(outside, d / ".claude")
        clone.strip_agent_config(d)
        self.assertFalse(os.path.lexists(d / ".claude"))
        self.assertTrue((outside / "secret.txt").exists())

    def test_pr_context_capped(self):
        d = self.tmp()
        meta = type("M", (), {"title": "a\nb", "base_ref": "main", "body": "é" * 30000})()
        clone.write_pr_context(d, meta)
        text = (d / "pr-context.md").read_bytes()
        self.assertTrue(text.startswith(b"# a b\n\n**Base:** main\n\n"))
        self.assertLessEqual(len(text), 20000 + 100)


class Scan(unittest.TestCase):
    def test_forms_and_shapes(self):
        s = Scanner([F.TOKEN])
        for text in (F.TOKEN, F.b64(F.TOKEN), "Authorization: basic " + F.b64("x-access-token:" + F.TOKEN), "http.extraheader", "sk-ant-abc", "ghp_x",
                     "github_pat_x", "gho_x", "xx" + F.b64("pad" + F.TOKEN) + "yy", "x" + F.b64("ab" + F.TOKEN)):
            self.assertIsNotNone(s.hit(text), text)

    def test_high_entropy(self):
        self.assertIsNotNone(Scanner().hit("key=Zk3Qp8Xv2LmN9aRt5YbW7cDfGh1JsKe4UoIp6"))

    def test_ordinary_text_passes(self):
        s = Scanner([F.TOKEN])
        for text in ("a" * 40, SHA40 := "0123456789abcdef" * 2 + "01234567", "/home/user/orchestrator-work/20261223T101010-abc123/out/Findings-review-pr-7.json",
                     "3f2b8c1e-aaaa-bbbb-cccc-0123456789ab", "very_long_function_name_for_something_here_and_more", "plain log line 42"):
            self.assertIsNone(s.hit(text), text)

    def test_tail_is_capped_and_scanned(self):
        text = "\n".join(["y" * 500] * 40 + [F.TOKEN])
        out = tail_lines(text, Scanner([F.TOKEN]))
        self.assertEqual(len(out), 15)
        self.assertEqual(out[-1], "[redacted]")
        self.assertTrue(all(len(x) <= 300 for x in out))


class SharedScrubList(unittest.TestCase):
    def test_python_list_matches_sandbox_and_host(self):  # (e)
        from test_scrub import ps_names, sh_names
        self.assertEqual(set(clone.AGENT_CONFIG_NAMES), ps_names())
        self.assertEqual(set(clone.AGENT_CONFIG_NAMES), sh_names())
        self.assertEqual(len(clone.AGENT_CONFIG_NAMES), len(set(clone.AGENT_CONFIG_NAMES)))


if __name__ == "__main__":
    unittest.main()
