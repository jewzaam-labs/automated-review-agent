"""Regression tests for the findings of the PR #16 review (one critical, eleven important)."""
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

import orch_fakes as F
from orchestrator import clone, proc
from orchestrator.deadline import Deadline
from orchestrator.errors import StepError
from orchestrator.github import GitHub
from orchestrator.post import Poster
from orchestrator.proc import Result, Runner
from orchestrator.run import run_review
from orchestrator.scan import Scanner, tail_lines


class Tmp(unittest.TestCase):
    def tmp(self):
        d = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def meta(self):
        return type("M", (), {"title": "t", "base_ref": "main", "body": "b"})()


class PrContextSymlink(Tmp):  # C0
    def test_symlink_named_pr_context_is_replaced_not_followed(self):
        d, outside = self.tmp(), self.tmp()
        victim = outside / "victim.txt"
        victim.write_text("keep me")
        try:
            os.symlink(victim, d / "pr-context.md")
        except (OSError, NotImplementedError):
            self.skipTest("cannot create symlinks here")
        clone.write_pr_context(d, self.meta())
        self.assertEqual(victim.read_text(), "keep me")
        self.assertTrue((d / "pr-context.md").is_file() and not (d / "pr-context.md").is_symlink())
        self.assertTrue((d / "pr-context.md").read_bytes().startswith(b"# t"))

    def test_directory_or_file_of_that_name_is_replaced(self):
        d = self.tmp()
        (d / "pr-context.md").mkdir()
        (d / "pr-context.md" / "x").write_text("x")
        clone.write_pr_context(d, self.meta())
        self.assertTrue((d / "pr-context.md").is_file())
        clone.write_pr_context(d, self.meta())  # a second write over a regular file
        self.assertTrue((d / "pr-context.md").is_file())

    def test_a_link_left_after_the_write_fails_the_clone(self):
        d = self.tmp()
        with mock.patch.object(pathlib.Path, "is_symlink", return_value=True), self.assertRaises(StepError) as cm:  # the check after the write sees a link
            clone.write_pr_context(d, self.meta())
        self.assertEqual(cm.exception.reason, "clone_failed")


class DetailsNameThePath(Tmp):  # I2
    def test_strip_failure_names_the_path(self):
        d = self.tmp()
        (d / "sub").mkdir()
        (d / "sub" / "CLAUDE.md").write_text("x")
        with mock.patch.object(clone, "_rm", side_effect=PermissionError("no")), self.assertRaises(StepError) as cm:
            clone.strip_agent_config(d)
        self.assertIn("sub/CLAUDE.md", cm.exception.detail)
        self.assertIn("PermissionError", cm.exception.detail)


class Scan(unittest.TestCase):  # I9, I10
    def test_secret_straddling_the_width_is_not_logged_in_part(self):
        s = Scanner([F.TOKEN])
        line = "x " * 144 + F.TOKEN  # the token starts at column 288 and ends after the cut at 300
        out = tail_lines(line, s)
        self.assertEqual(out, ["[redacted]"])
        self.assertNotIn(F.TOKEN[:6], "".join(out))

    def test_unsplit_secret_with_dash_or_slash_is_found_but_paths_pass(self):
        s = Scanner()
        self.assertEqual(s.hit("k=Zk3Qp8Xv2LmN9aRt5YbW-7cDfGh1JsKe4UoIp6QwErT"), "high entropy")
        self.assertEqual(s.hit("k=Zk3Qp8Xv2LmN9aRt5YbW/7cDfGh1JsKe4UoIp6QwErT"), "high entropy")
        for ok in ("/opt/orchestrator/orchestrator/threads-and-more/some_long_module_name_for_the_helper.py", "3f2b8c1e-aaaa-bbbb-cccc-0123456789ab",
                   "validate-supplementary-findings-from-the-last-run"):
            self.assertIsNone(s.hit(ok), ok)


class RunnerBounded(unittest.TestCase):  # I5
    def test_communicate_after_the_kill_is_bounded(self):
        calls = []

        class P:
            pid, returncode = 1, None
            stdout = stderr = io.StringIO()

            def communicate(self, timeout=None):
                calls.append(timeout)
                raise subprocess.TimeoutExpired("x", timeout)

            def kill(self):
                calls.append("kill")

        with mock.patch.object(subprocess, "Popen", return_value=P()), mock.patch.object(proc, "kill_tree"):
            r = Runner().run(["x"], timeout=1)
        self.assertTrue(r.timed_out)
        self.assertEqual(calls, [1, "kill", proc.DRAIN_S])

    def test_a_real_timeout_returns(self):
        r = Runner().run([__import__("sys").executable, "-c", "import time; time.sleep(60)"], timeout=1)
        self.assertTrue(r.timed_out)


class GitHubErrors(unittest.TestCase):  # I3
    def test_error_body_message_reaches_the_detail(self):
        gh = GitHub("t", lambda u, h: (403, json.dumps({"message": "API rate limit\nexceeded for user"}).encode()))
        with self.assertRaises(StepError) as cm:
            gh.pr_meta("o", "r", 1)
        self.assertIn("answered 403: API rate limit exceeded for user", cm.exception.detail)

    def test_non_json_body_is_ignored(self):
        with self.assertRaises(StepError) as cm:
            GitHub("t", lambda u, h: (502, b"<html>")).pr_meta("o", "r", 1)
        self.assertTrue(cm.exception.detail.endswith("answered 502"))

    def test_message_is_capped_and_scanned_by_the_logger(self):
        gh = GitHub("t", lambda u, h: (401, json.dumps({"message": "x" * 900 + F.TOKEN}).encode()))
        with self.assertRaises(StepError) as cm:
            gh.pr_meta("o", "r", 1)
        self.assertNotIn(F.TOKEN, cm.exception.detail)  # past the 200-char cap


class Pipeline(Tmp):
    def go(self, **kw):
        tmp = self.tmp()
        cfg, deps, log, buf, runner, poster = F.build(tmp, **kw)
        return run_review(cfg, deps, F.URL, log), buf, runner, poster

    def test_the_deadline_caps_every_child_call(self):  # I1
        out, buf, runner, poster = self.go(deadline_s=100, post=True, http=F.make_http(reviews=F.GOOD_REVIEW))
        self.assertTrue(out.ok, buf.getvalue())
        self.assertTrue(runner.timeouts and all(t <= 100 for t in runner.timeouts), runner.timeouts)
        self.assertTrue(poster.timeouts and all(t <= 100 for t in poster.timeouts), poster.timeouts)

    def test_a_clone_that_outlives_the_deadline_is_a_deadline_failure(self):  # I1
        class Slow(F.FakeRunner):
            def run(self, argv, **kw):
                if list(argv)[:2] == ["git", "fetch"]:
                    return Result(-1, "", "", True)
                return super().run(argv, **kw)
        tmp = self.tmp()
        cfg, deps, log, buf, runner, poster = F.build(tmp, runner=Slow(), deadline_s=0.5)
        ticks = iter([1000.0, 1000.0])
        deps.clock = lambda: next(ticks, 1010.0)  # the deadline is created and the run started at 1000; every later look is past it
        out = run_review(cfg, deps, F.URL, log)
        self.assertEqual((out.step, out.reason), ("deadline", "deadline_exceeded"))

    def test_unexpected_exception_logs_a_scanned_traceback_tail(self):  # I6
        class Boom(F.FakeRunner):
            def run(self, argv, **kw):
                if list(argv)[:3] == ["openshell", "sandbox", "upload"]:
                    raise RuntimeError("secret detail " + F.TOKEN)
                return super().run(argv, **kw)
        out, buf, *_ = self.go(runner=Boom())
        self.assertEqual((out.step, out.reason), ("upload", "other"))
        fail = [r for r in F.records(buf) if r["msg"] == "step failed"][0]
        self.assertTrue(1 <= len(fail["tail"]) <= 15)
        self.assertTrue(any("RuntimeError" in x or "[redacted]" in x for x in fail["tail"]))
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_heartbeat_while_the_recipe_runs(self):  # I7
        out, buf, *_ = self.go(runner=F.FakeRunner(statuses=tuple(["running"] * 12 + ["done 0"])))
        self.assertTrue(out.ok, buf.getvalue())
        beats = [r for r in F.records(buf) if r["msg"] == "recipe running"]
        self.assertGreaterEqual(len(beats), 1)
        self.assertGreaterEqual(beats[0]["elapsed_s"], 300)
        starts = [r["step"] for r in F.records(buf) if r["msg"] == "step start"]
        self.assertEqual(starts[:3], ["strip", "create", "upload"])

    def test_failed_delete_warning_names_the_sandbox_and_leftover_cleanup_is_logged(self):  # I8
        out, buf, runner, _ = self.go(runner=F.FakeRunner(delete_ok=False))
        recs = F.records(buf)
        warn = [r for r in recs if r["msg"] == "sandbox delete failed"][0]
        self.assertRegex(warn["sandbox"], r"^ra-[0-9a-f]{12}$")
        left = [r for r in recs if r["msg"] == "leftover sandbox cleanup"][0]
        self.assertEqual(left["rc"], 1)


class PosterDiagnostics(Tmp):  # I4
    def poster(self, result):
        class R:
            def run(self, argv, *, timeout, env=None, cwd=None):
                return result
        d = self.tmp()
        script = d / "skills" / "review" / "scripts"
        script.mkdir(parents=True)
        (script / "post-review.py").write_text("")
        return Poster(R(), Scanner([F.TOKEN]), str(d)), d

    def test_unparseable_dry_run_output_has_a_tail(self):
        p, d = self.poster(Result(0, "Traceback...\nValueError: boom\n"))
        with self.assertRaises(StepError) as cm:
            p.build(F.URL, F.SHA, "f.json", F.TOKEN, d / "c")
        self.assertIn("ValueError: boom", cm.exception.tail)

    def test_stderr_of_a_successful_run_is_logged_scanned(self):
        p, d = self.poster(Result(0, "{}", "warning: PR head is aaaaaaa\n" + F.TOKEN))
        buf = io.StringIO()
        from orchestrator.logs import Log
        p.build(F.URL, F.SHA, "f.json", F.TOKEN, d / "c", log=Log(Scanner([F.TOKEN]), buf))
        rec = json.loads(buf.getvalue())
        self.assertEqual(rec["tail"], ["warning: PR head is aaaaaaa", "[redacted]"])
        self.assertNotIn(F.TOKEN, buf.getvalue())

    def test_missing_script_names_the_path(self):
        with self.assertRaises(StepError) as cm:
            Poster(Runner(), Scanner(), "/nonexistent").build(F.URL, F.SHA, "f", "t", "/tmp/x")
        self.assertIn("post-review.py", cm.exception.detail)
        self.assertIn("nonexistent", cm.exception.detail)


class CliNumbers(unittest.TestCase):  # I0
    def test_non_numeric_env_is_a_configuration_error(self):
        from orchestrator import cli
        env = {"GITHUB_TOKEN": F.TOKEN, "OPENSHELL_IMAGE": "i", "OPENSHELL_PROVIDER": "p", "OPENSHELL_POLICY": "q",
               "ORCH_DEADLINE_S": "soon", "ORCH_MAX_OUT_BYTES": "lots", "ORCH_POLL_INTERVAL_S": "x"}
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cli.main(["--pr", F.URL], stream=buf), 2)
        missing = json.loads(buf.getvalue().splitlines()[0])["missing"]
        for name in ("ORCH_DEADLINE_S", "ORCH_MAX_OUT_BYTES", "ORCH_POLL_INTERVAL_S"):
            self.assertTrue(any(name in m for m in missing), missing)


if __name__ == "__main__":
    unittest.main()
