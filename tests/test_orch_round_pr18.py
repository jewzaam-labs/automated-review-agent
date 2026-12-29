"""PR 18 round 2 (I0..I6): token expiry fallback, create seconds on failure, poll gauge vs read failures, stale gauge series,
guarded gateway call, stderr tails, reaper ownership (`rw-` for the watch Deployment)."""
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import orch_fakes as F
import test_orch_watch as W
from orchestrator import cli
from orchestrator import metrics as M
from orchestrator.errors import StepError
from orchestrator.proc import Result
from orchestrator.run import run_review, sandbox_name
from orchestrator.sandbox import own_sandboxes

P = "automated-review/"
EXPIRY = "autoreview_github_token_expiry_timestamp_seconds"


class Expiry(W.Base):
    def test_fallback_is_used_when_no_header_and_the_header_wins(self):
        w = self.watcher([])
        self.assertNotIn(EXPIRY + " ", w.metrics.render().split("TYPE " + EXPIRY)[1])
        cfg = W.Config("t", self.tmp, "i", "p", "pol", post=True)
        cfg.token_expires_at = 1800000000.0
        w2 = W.Watcher(cfg, type("D", (), {"github": self.gh})(), W.Log(W.Scanner([]), self.buf), self.file, ("o",), 60, 2, 1.0, self.review, lambda: 0, None)
        self.assertIn(EXPIRY + " 1800000000", w2.metrics.render())
        w2.metrics.github_headers({"github-authentication-token-expiration": "2027-01-01 00:00:00 UTC"}, read=True)
        self.assertIn(EXPIRY + " 1798761600", w2.metrics.render())

    def test_config_value_forms(self):
        self.assertEqual(M.parse_config_expiry("2027-01-01"), 1798761600.0)
        self.assertEqual(M.parse_config_expiry("2027-01-01T00:00:00Z"), 1798761600.0)
        self.assertEqual(M.parse_config_expiry("2027-01-01T02:00:00+02:00"), 1798761600.0)
        with self.assertRaises(ValueError):
            M.parse_config_expiry("next friday")

    def test_cli_invalid_value_is_a_configuration_problem(self):
        env = {"GITHUB_TOKEN": F.TOKEN, "ORCH_GITHUB_TOKEN_EXPIRES_AT": "soon"}
        with mock.patch.dict(os.environ, env, clear=True):
            buf = __import__("io").StringIO()
            rc = cli.main(["--watch", "x", "--image", "i", "--provider", "p", "--policy", "q"], stream=buf)
        self.assertEqual(rc, 2)
        self.assertIn("ORCH_GITHUB_TOKEN_EXPIRES_AT", buf.getvalue())

    def test_cli_watch_sets_expiry_and_the_rw_prefix_one_shot_keeps_ra(self):
        seen = []
        env = {"GITHUB_TOKEN": F.TOKEN, "ORCH_GITHUB_TOKEN_EXPIRES_AT": "2027-01-01"}
        args = ["--image", "i", "--provider", "p", "--policy", "q"]
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(cli, "_watch", lambda cfg, *a: seen.append(cfg) or 0), \
                mock.patch.object(cli, "run_review", lambda cfg, *a: seen.append(cfg) or W.Outcome(True)):
            cli.main(["--watch", "x", *args], stream=__import__("io").StringIO())
            cli.main(["--pr", F.URL, *args], stream=__import__("io").StringIO())
        self.assertEqual((seen[0].sandbox_prefix, seen[0].token_expires_at), ("rw-", 1798761600.0))
        self.assertEqual(seen[1].sandbox_prefix, "ra-")


class CreateSeconds(unittest.TestCase):
    def run_with(self, create_ok):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp, runner=F.FakeRunner(create_ok=create_ok))
        deps.metrics = M.Metrics(repos=["o/r"], strict=True)
        return run_review(cfg, deps, F.URL, log), deps.metrics.render()

    def test_failed_create_is_in_the_histogram_and_the_step_duration(self):
        out, text = self.run_with(False)
        self.assertEqual(out.reason, "sandbox_create_failed")
        self.assertIn("autoreview_sandbox_create_seconds_count 1", text)
        self.assertIn('autoreview_review_duration_seconds_count{repo="o/r",step="create"} 1', text)  # sweep: a failed step has a duration too

    def test_successful_create_is_counted_once(self):
        _, text = self.run_with(True)
        self.assertIn("autoreview_sandbox_create_seconds_count 1", text)


class PollAndReads(W.Base):
    def test_unreadable_pr_does_not_freeze_the_poll_gauge(self):
        self.gh.set(1)
        self.gh.set(2)
        self.gh.fail.add(1)
        w = self.watcher([W.U % 1, W.U % 2])
        w.tick()
        out = w.metrics.render()
        self.assertIn("\nautoreview_last_poll_success_timestamp_seconds ", out)
        self.assertIn('autoreview_pr_read_failures_total{step="clone",reason="github_api_error"} 1', out)
        self.assertEqual(self.calls, [2])

    def test_unreadable_worklist_does_not_advance_it(self):
        w = self.watcher([])
        self.file.unlink()
        w.tick()
        self.assertNotIn("\nautoreview_last_poll_success_timestamp_seconds ", w.metrics.render())

    def test_failed_has_status_read_is_a_read_failure(self):
        self.gh.set(1, labels=[P + "error"])

        def boom(*a, **k):
            raise StepError("clone", "github_api_error", "GET answered 502")
        self.gh.has_status = boom
        w = self.watcher([W.U % 1])
        w.tick()
        self.assertIn('autoreview_pr_read_failures_total{step="clone",reason="github_api_error"} 1', w.metrics.render())
        self.assertEqual(self.calls, [])  # the label keeps blocking


class StaleSeries(W.Base):
    def test_a_repo_that_leaves_the_list_drops_to_zero_and_so_does_an_empty_list(self):
        self.gh.set(1, labels=[P + "ready"])
        self.gh.reviewed.add((1, "s1"))
        w = self.watcher([W.U % 1])
        w.tick()
        self.assertIn('autoreview_prs{state="ready",repo="o/r"} 1', w.metrics.render())
        self.file.write_text("", encoding="utf-8")
        w.tick()
        out = w.metrics.render()
        self.assertIn('autoreview_prs{state="ready",repo="o/r"} 0', out)
        self.assertNotIn('repo="other"', out)
        w.tick()  # nothing left to zero; the series stays at 0
        self.assertIn('autoreview_prs{state="ready",repo="o/r"} 0', w.metrics.render())

    def test_one_repo_removed_while_another_stays(self):
        self.gh.set(1, labels=[P + "ready"])
        self.gh.reviewed |= {(1, "s1"), (2, "s1")}
        self.gh.meta[2] = self.gh.meta[1].__class__("o", "q", 2, "s1", "main", "t", "b", "open", False, "o/q", "https://github.com/o/q/pull/2", (P + "findings",))
        w = self.watcher([W.U % 1, "https://github.com/o/q/pull/2"])
        w.tick()
        self.file.write_text("https://github.com/o/q/pull/2", encoding="utf-8")
        w.tick()
        out = w.metrics.render()
        self.assertIn('autoreview_prs{state="ready",repo="o/r"} 0', out)
        self.assertIn('autoreview_prs{state="findings",repo="o/q"} 1', out)


class GatewayGuard(W.Base):
    def with_runner(self, runner):
        w = self.watcher([W.U % 1])
        w.deps.runner = runner
        return w

    def test_a_spawn_failure_pauses_reviews_and_never_kills_the_loop(self):
        self.gh.set(1)

        class Boom(F.FakeRunner):
            def run(self, argv, **kw):
                raise FileNotFoundError("openshell")
        w = self.with_runner(Boom())
        w.tick()
        self.assertFalse(w.gateway_ok)
        self.assertEqual(self.calls, [])
        self.assertIn("autoreview_gateway_up 0", w.metrics.render())
        self.assertEqual(self.msgs("gateway unreachable")[0]["reason"], "gateway_unreachable")

    def test_a_reaper_spawn_failure_is_a_warning_and_the_next_name_is_still_tried(self):
        listing = "rw-aaaaaaaaaaaa\nrw-bbbbbbbbbbbb\n"
        tried = []
        self.gh.set(1)  # the PR must be readable: the reaper waits while a head is unknown

        class R(F.FakeRunner):
            def run(self, argv, **kw):
                if argv[:3] == ["openshell", "sandbox", "list"]:
                    return Result(0, listing)
                tried.append(argv[3])
                raise OSError("no such file")
        w = self.with_runner(R())
        w.cfg.sandbox_prefix = "rw-"
        w.tick()
        self.assertEqual(tried, ["rw-aaaaaaaaaaaa", "rw-bbbbbbbbbbbb"])
        self.assertEqual(len(self.msgs("reap failed")), 2)


class Tails(W.Base):
    def test_gateway_unreachable_carries_the_stderr_tail(self):
        w = self.watcher([])
        w.deps.runner = F.FakeRunner(gateway_ok=False)  # stderr "connection refused"
        w.tick()
        self.assertEqual(self.msgs("gateway unreachable")[0]["tail"], ["connection refused"])

    def test_reap_failed_carries_the_stderr_tail(self):
        class R(F.FakeRunner):
            def run(self, argv, **kw):
                if argv[:3] == ["openshell", "sandbox", "list"]:
                    return Result(0, "ra-aaaaaaaaaaaa\n")
                return Result(1, "", "permission denied")
        w = self.watcher([])
        w.deps.runner = R()
        w.tick()
        self.assertEqual(self.msgs("reap failed")[0]["tail"], ["permission denied"])


class ReaperOwnership(W.Base):
    LIST = "ra-0123456789ab\nrw-aaaaaaaaaaaa\nrw-0123456789ab\nra-bbbbbbbbbbbb\nxrw-cccccccccccc\nrw-dddddddddddd-x\n"

    def deleted(self, prefix):
        calls = []

        class R(F.FakeRunner):
            def run(s, argv, **kw):
                if argv[:3] == ["openshell", "sandbox", "list"]:
                    return Result(0, self.LIST)
                calls.append(argv[3])
                return Result(0)
        w = self.watcher([])
        w.deps.runner = R()
        if prefix:
            w.cfg.sandbox_prefix = prefix
        w.deps.live.add("rw-0123456789ab")
        w.tick()
        return calls

    def test_watch_prefix_reaps_only_rw_and_never_ra(self):
        self.assertEqual(self.deleted("rw-"), ["rw-aaaaaaaaaaaa"])

    def test_one_shot_default_still_matches_ra_only(self):
        self.assertEqual(self.deleted(None), ["ra-0123456789ab", "ra-bbbbbbbbbbbb"])

    def test_names_and_listing_follow_the_prefix(self):
        self.assertEqual(sandbox_name("o/r", 7, F.SHA)[:3], "ra-")
        n = sandbox_name("o/r", 7, F.SHA, "rw-")
        self.assertRegex(n, r"^rw-[0-9a-f]{12}$")
        self.assertEqual(own_sandboxes(f"{n}\nra-0123456789ab", "rw-"), [n])

    def test_run_review_uses_the_configured_prefix(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp)
        cfg.sandbox_prefix = "rw-"
        self.assertTrue(run_review(cfg, deps, F.URL, log).ok, buf.getvalue())
        creates = [c for c in runner.calls if c[:3] == ["openshell", "sandbox", "create"]]
        self.assertTrue(creates[0][4].startswith("rw-"))


if __name__ == "__main__":
    unittest.main()
