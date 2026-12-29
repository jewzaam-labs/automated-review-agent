"""Phase 3 remainder: /metrics (closed label sets), gateway check, head-bound error status, running status, the reaper."""
import json
import re
import shutil
import tempfile
import unittest
import urllib.request
from pathlib import Path

import orch_fakes as F
import test_orch_watch as W
from orchestrator import metrics as M
from orchestrator.errors import REASONS, STEPS
from orchestrator.github import STATES, GitHub, Body
from orchestrator.proc import Result
from orchestrator.run import Outcome, run_review
from orchestrator.worklist import ERROR_CONTEXT, RUNNING_CONTEXT, serve_health

P = "automated-review/"

# The design's Observability table, verbatim: name -> (type, label names).
DESIGN = {
    "autoreview_prs": ("gauge", ("state", "repo")),
    "autoreview_discovered_prs": ("gauge", ("repo",)),
    "autoreview_reviews_total": ("counter", ("repo", "result")),
    "autoreview_review_failures_total": ("counter", ("repo", "step", "reason")),
    "autoreview_review_duration_seconds": ("histogram", ("repo", "step")),
    "autoreview_reviews_in_flight": ("gauge", ()),
    "autoreview_queue_wait_seconds": ("histogram", ()),
    "autoreview_findings_total": ("counter", ("repo", "severity")),
    "autoreview_orphan_reaps_total": ("counter", ("kind", "result")),
    "autoreview_review_requests_total": ("counter", ("repo", "result")),
    "autoreview_mark_ready_total": ("counter", ("repo", "result")),
    "autoreview_permit_consumed_total": ("counter", ("repo", "result")),
    "autoreview_sandbox_create_seconds": ("histogram", ()),
    "autoreview_last_poll_success_timestamp_seconds": ("gauge", ()),
    "autoreview_pr_read_failures_total": ("counter", ("step", "reason")),
    "autoreview_pr_reads_skipped_total": ("counter", ()),
    "autoreview_gateway_up": ("gauge", ()),
    "autoreview_github_rate_limit_remaining": ("gauge", ("owner", "resource")),
    "autoreview_github_token_expiry_timestamp_seconds": ("gauge", ()),
    "claude_turn_cost_usd_total": ("counter", ("source", "model")),
    "claude_turn_tokens_total": ("counter", ("source", "model", "type")),
    "claude_turn_quota_delta_ratio_total": ("counter", ("source", "window")),
    "claude_turn_count_total": ("counter", ("source",)),
    "claude_turn_quota_delta_skipped_total": ("counter", ("reason",)),
}
SAMPLE = re.compile(r'^([a-z_]+?)(?:_bucket|_sum|_count)?(\{.*\})? (\S+)$')


def samples(text):
    """[(metric name, {label: value}, value)] from exposition text; histogram suffixes folded into the metric name."""
    out = []
    for ln in text.splitlines():
        if ln.startswith("#") or not ln:
            continue
        m = SAMPLE.match(ln)
        assert m, ln
        labels = dict(re.findall(r'(\w+)="([^"]*)"', m.group(2) or ""))
        out.append((m.group(1), labels, m.group(3)))
    return out


class Spec(unittest.TestCase):
    def test_names_types_and_label_names_are_the_design_table(self):
        self.assertEqual({n: (k, tuple(lb)) for n, (k, _, lb, _) in M.SPEC.items()}, DESIGN)

    def test_closed_sets_match_the_design(self):
        self.assertEqual(M.SPEC["autoreview_review_failures_total"][2]["reason"], REASONS)
        self.assertEqual(M.SPEC["autoreview_review_failures_total"][2]["step"], STEPS)
        self.assertEqual(M.SPEC["autoreview_prs"][2]["state"], STATES)
        self.assertEqual(M.RESULTS, ("posted", "failed", "cancelled"))

    def test_unrecognised_values(self):
        m = M.Metrics(["o/r"], strict=True)
        m.inc("autoreview_review_failures_total", repo="O/R", step="run", reason="some error text with PR #7")
        m.inc("autoreview_review_failures_total", repo="evil/x", step="run", reason="clone_failed")
        got = {tuple(sorted(lb.items())) for n, lb, _ in samples(m.render()) if n == "autoreview_review_failures_total"}
        self.assertEqual(got, {(("reason", "other"), ("repo", "o/r"), ("step", "run")), (("reason", "clone_failed"), ("repo", "other"), ("step", "run"))})
        for bad in (dict(repo="o/r", step="nope", reason="other"), dict(repo="o/r", step="run"), dict(repo="o/r", step="run", reason="other", pr="7")):
            with self.assertRaises(ValueError):
                m.inc("autoreview_review_failures_total", **bad)
        with self.assertRaises(ValueError):
            m.inc("autoreview_findings_total", repo="o/r", severity="blocker")
        quiet = M.Metrics(["o/r"])  # not strict: a bad call is swallowed, never a review failure
        quiet.inc("autoreview_findings_total", repo="o/r", severity="blocker")
        self.assertNotIn("blocker", quiet.render())

    def test_histogram_text(self):
        m = M.Metrics(strict=True)
        m.observe("autoreview_sandbox_create_seconds", 3)
        m.observe("autoreview_sandbox_create_seconds", 700)
        t = m.render()
        self.assertIn("# TYPE autoreview_sandbox_create_seconds histogram", t)
        self.assertIn('autoreview_sandbox_create_seconds_bucket{le="5"} 1', t)
        self.assertIn('autoreview_sandbox_create_seconds_bucket{le="+Inf"} 2', t)
        self.assertIn("autoreview_sandbox_create_seconds_sum 703", t)
        self.assertIn("autoreview_sandbox_create_seconds_count 2", t)


class EveryEmittedSeriesIsInTheClosedSets(unittest.TestCase):
    """The design's test: drive real review paths (success, each kind of failure) and check every emitted label value."""

    def run_one(self, **kw):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp, **kw)
        deps.metrics = self.m
        return run_review(cfg, deps, F.URL, log)

    def test_label_values(self):
        self.m = M.Metrics(["o/r"], strict=True)
        self.run_one(post=True, http=F.make_http(reviews=F.GOOD_REVIEW))
        self.run_one(runner=F.FakeRunner(gateway_ok=False))
        self.run_one(runner=F.FakeRunner(create_ok=False))
        self.run_one(runner=F.FakeRunner(statuses=("running",)), deadline_s=100)
        self.run_one(http=lambda u, h: (500, b""))
        self.m.github_headers({"X-RateLimit-Remaining": "4999", "X-RateLimit-Resource": "weird"}, True)
        sets = {n: lb for n, (_, _, lb, _) in M.SPEC.items()}
        seen = set()
        for name, labels, _ in samples(self.m.render()):
            self.assertIn(name, DESIGN)
            seen.add(name)
            self.assertEqual(set(labels) - {"le"}, set(sets[name]), name)
            for k, v in labels.items():
                if k == "le":
                    continue
                if k == "repo":
                    self.assertIn(v, ("o/r", "other"))
                elif k == "owner":
                    self.assertEqual(v, "other")
                else:
                    self.assertIn(v, sets[name][k], f"{name} {k}={v}")
        for name in ("autoreview_reviews_total", "autoreview_review_failures_total", "autoreview_findings_total", "autoreview_gateway_up",
                     "autoreview_review_duration_seconds", "autoreview_sandbox_create_seconds", "autoreview_github_rate_limit_remaining"):
            self.assertIn(name, seen)
        text = self.m.render()
        self.assertNotIn(F.SHA, text)
        self.assertNotIn("pull/7", text)
        self.assertIn('autoreview_review_failures_total{repo="o/r",step="create",reason="gateway_unreachable"} 1', text)
        self.assertIn('autoreview_review_failures_total{repo="o/r",step="create",reason="sandbox_create_failed"} 1', text)
        self.assertIn('autoreview_review_failures_total{repo="o/r",step="deadline",reason="deadline_exceeded"} 1', text)
        self.assertIn('autoreview_reviews_total{repo="o/r",result="posted"} 1', text)
        self.assertIn('autoreview_findings_total{repo="o/r",severity="critical"} 1', text)
        self.assertIn("autoreview_github_rate_limit_remaining{owner=\"other\",resource=\"other\"} 4999", text)
        self.assertIn("autoreview_gateway_up 1", text)  # the last create-step run reached the gateway

    def test_gateway_down_makes_no_sandbox_attempt(self):
        self.m = M.Metrics(["o/r"], strict=True)
        runner = F.FakeRunner(gateway_ok=False)
        out = self.run_one(runner=runner)
        self.assertEqual(out.reason, "gateway_unreachable")
        self.assertIn("autoreview_gateway_up 0", self.m.render())
        self.assertFalse(any(c[:3] == ["openshell", "sandbox", "create"] for c in runner.calls))


class Headers(unittest.TestCase):
    def gh(self, headers, m=None):
        self.m = m or M.Metrics(strict=True)

        def http(url, h, method=None, data=None):
            return 200, Body(b"{}") if False else _with(b"{}", headers)
        g = GitHub("t", http)
        g.on_headers = self.m.github_headers
        return g

    def test_rate_limit_and_expiry_from_get(self):
        g = self.gh({"X-RateLimit-Remaining": "123", "X-RateLimit-Resource": "core",
                     "github-authentication-token-expiration": "2027-01-02 03:04:05 UTC"})
        g.get("/x", "clone")
        t = self.m.render()
        self.assertIn('autoreview_github_rate_limit_remaining{owner="other",resource="core"} 123', t)
        self.assertIn("autoreview_github_token_expiry_timestamp_seconds 1798859045", t)

    def test_owner_label_one_series_per_allowed_owner(self):
        m = M.Metrics(owners=["Jewzaam-Labs", "jewzaam"], strict=True)
        h = lambda n: {"X-RateLimit-Remaining": n, "X-RateLimit-Resource": "core"}  # noqa: E731
        m.github_headers(h("7000"), True, "jewzaam-labs")
        m.github_headers(h("4000"), True, "jewzaam")
        m.github_headers(h("1"), True, "Evil")
        m.github_headers(h("2"), True, "")
        t = m.render()
        self.assertIn('autoreview_github_rate_limit_remaining{owner="jewzaam-labs",resource="core"} 7000', t)
        self.assertIn('autoreview_github_rate_limit_remaining{owner="jewzaam",resource="core"} 4000', t)
        self.assertIn('autoreview_github_rate_limit_remaining{owner="other",resource="core"} 2', t)
        self.assertNotIn("evil", t.lower())

    def test_absent_expiry_emits_nothing_and_writes_ignore_it(self):
        g = self.gh({"X-RateLimit-Remaining": "5", "X-RateLimit-Resource": "core"})
        g.get("/x", "clone")
        self.assertNotIn("\nautoreview_github_token_expiry_timestamp_seconds ", self.m.render())
        g = self.gh({"github-authentication-token-expiration": "2027-01-02 03:04:05 UTC"})
        g._write("POST", "/x", {})
        self.assertNotIn("\nautoreview_github_token_expiry_timestamp_seconds ", self.m.render())

    def test_offset_form_and_garbage(self):
        self.assertEqual(M.parse_expiry("2027-01-02 03:04:05 -0500"), M.parse_expiry("2027-01-02 08:04:05 UTC"))
        m = M.Metrics(strict=False)
        m.github_headers({"github-authentication-token-expiration": "soon"}, True)
        m.github_headers({"X-RateLimit-Remaining": "x"}, True)
        m.github_headers(None, True)

    def test_plain_two_tuple_transports_still_work(self):
        g = GitHub("t", lambda u, h: (200, b"{}"))
        self.assertEqual(g.get("/x", "clone"), {})


def _with(data, headers):
    b = Body(data)
    b.headers = headers
    return b


class StatusApi(unittest.TestCase):
    def test_set_and_read(self):
        sent = []

        def http(url, headers, method=None, data=None):
            sent.append((method, url.split("api.github.com")[1], data))
            if method == "POST":
                return 201, b"{}"
            return 200, json.dumps({"statuses": [{"context": ERROR_CONTEXT, "state": "error"}, {"context": "ci", "state": "success"}]}).encode()
        g = GitHub("t", http)
        self.assertEqual(g.set_status("o", "r", "abc", ERROR_CONTEXT, "error", "x" * 300), "")
        self.assertEqual(sent[0], ("POST", "/repos/o/r/statuses/abc", {"state": "error", "context": ERROR_CONTEXT, "description": "x" * 140}))
        self.assertTrue(g.has_status("o", "r", "abc", ERROR_CONTEXT, "error"))
        self.assertFalse(g.has_status("o", "r", "abc", ERROR_CONTEXT, "success"))
        self.assertTrue(sent[1][1].startswith("/repos/o/r/commits/abc/status"))
        self.assertIn("403", GitHub("t", lambda *a: (403, b'{"message": "no"}')).set_status("o", "r", "abc", "c", "error"))


class ErrorBoundToHead(W.Base):
    def setUp(self):
        super().setUp()
        self.gh.set(1)
        self.outcomes[1] = Outcome(False, step="run", reason="recipe_nonzero_exit", head_sha="s1")

    def test_error_sets_status_on_the_head_and_running_status_follows(self):
        w = self.watcher([W.U % 1])
        w.tick()
        self.assertEqual(self.gh.statuses[("s1", ERROR_CONTEXT)], ("error", "recipe_nonzero_exit"))
        self.assertEqual(self.gh.statuses[("s1", RUNNING_CONTEXT)], ("error", "recipe_nonzero_exit"))  # the hub shows it as failed

    def test_running_status_is_pending_while_reviewing_then_success(self):
        seen = []
        self.gh.set(2)
        orig = self.review

        def review(cfg, deps, url, log):
            seen.append(self.gh.statuses.get(("s1", RUNNING_CONTEXT)))
            return orig(cfg, deps, url, log)
        w = self.watcher([W.U % 2])
        w.review = review
        self.outcomes[2] = Outcome(True, head_sha="s1", posted=True)
        w.tick()
        self.assertEqual(seen, [("pending", "running")])
        self.assertEqual(self.gh.statuses[("s1", RUNNING_CONTEXT)][0], "success")
        self.assertNotIn(("s1", ERROR_CONTEXT), self.gh.statuses)

    def test_infra_failure_ends_running_without_a_failure_status(self):
        self.outcomes[1] = Outcome(False, step="create", reason="sandbox_create_failed", head_sha="s1")
        self.watcher([W.U % 1]).tick()
        self.assertEqual(self.gh.statuses[("s1", RUNNING_CONTEXT)][0], "success")
        self.assertNotIn(("s1", ERROR_CONTEXT), self.gh.statuses)

    def test_restart_same_head_stays_blocked(self):
        self.watcher([W.U % 1]).tick()
        self.calls.clear()
        self.watcher([W.U % 1]).tick()  # a new process
        self.assertEqual(self.calls, [])

    def test_restart_then_push_reviews_the_new_head(self):
        self.watcher([W.U % 1]).tick()
        self.calls.clear()
        self.gh.set(1, sha="s2", labels=[P + "error"])  # push: label survives, status is on s1 only
        w2 = self.watcher([W.U % 1])
        self.outcomes[1] = Outcome(True, head_sha="s2", posted=True)
        w2.tick()
        self.assertEqual(self.calls, [1])
        self.assertIn("stale error label, reviewing", [r["msg"] for r in map(json.loads, self.buf.getvalue().splitlines())])

    def test_no_label_no_status_call(self):
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True)
        self.watcher([W.U % 1]).tick()
        self.assertEqual(self.gh.status_reads, 0)

    def test_unreadable_status_keeps_the_label_blocking(self):
        self.watcher([W.U % 1]).tick()
        self.calls.clear()
        w2 = self.watcher([W.U % 1])
        self.gh.has_status = lambda *a, **k: (_ for _ in ()).throw(W.StepError("clone", "github_api_error", "500"))
        w2.tick()
        self.assertEqual(self.calls, [])

    def test_403_warns_once_and_falls_back_to_the_label(self):
        self.gh.status_fail = "POST /repos/o/r/statuses/<sha> answered 403: nope"
        w = self.watcher([W.U % 1])
        w.tick()
        self.gh.set(1, sha="s1", labels=[])
        self.gh.set(1, sha="s2")
        self.outcomes[1] = Outcome(False, step="run", reason="recipe_nonzero_exit", head_sha="s2")
        w.tick()
        warns = [r for r in map(json.loads, self.buf.getvalue().splitlines()) if "statuses not writable" in r["msg"]]
        self.assertEqual(len(warns), 1)
        self.assertEqual(self.gh.statuses, {})
        # the review outcome is unchanged: both ran and ended in the error label
        self.assertEqual(self.calls, [1, 1])
        self.assertIn(P + "error", self.gh.meta[1].labels)
        self.calls.clear()
        w.tick()  # same process: the in-memory failed head (and the label) still block
        self.assertEqual(self.calls, [])
        # Known limit, documented: after a restart with statuses still denied no head has the status, so the label reads as stale
        # and the head is reviewed once more (then errors again).
        self.watcher([W.U % 1]).tick()
        self.assertEqual(self.calls, [1])

    def test_removing_the_label_clears_the_error_status(self):
        w = self.watcher([W.U % 1])
        w.tick()
        self.gh.set(1, labels=[])
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True)
        w.tick()
        self.assertEqual(self.gh.statuses[("s1", ERROR_CONTEXT)][0], "success")

    def test_dry_run_writes_no_statuses(self):
        w = self.watcher([W.U % 1])
        w.cfg.post = False
        w.tick()
        self.assertEqual(self.gh.statuses, {})


class Gateway(W.Base):
    def with_runner(self, runner, **kw):
        w = self.watcher([W.U % 1], **kw)
        w.deps.runner = runner
        return w

    def test_unreachable_starts_nothing_and_sets_gauge(self):
        self.gh.set(1)
        w = self.with_runner(F.FakeRunner(gateway_ok=False))
        w.tick()
        self.assertEqual(self.calls, [])
        self.assertIn("gateway unreachable", self.reasons())
        w2 = [r for r in map(json.loads, self.buf.getvalue().splitlines()) if r["msg"] == "gateway unreachable"][0]
        self.assertEqual((w2["step"], w2["reason"]), ("create", "gateway_unreachable"))
        self.assertIn("autoreview_gateway_up 0", w.metrics.render())

    def test_back_up_reviews_next_tick(self):
        self.gh.set(1)
        r = F.FakeRunner(gateway_ok=False)
        w = self.with_runner(r)
        w.tick()
        r.gateway_ok = True
        w.tick()
        self.assertEqual(self.calls, [1])
        self.assertIn("autoreview_gateway_up 1", w.metrics.render())


class Reaper(W.Base):
    LIST = ("NAME            PHASE\nra-0123456789ab  Ready\nra-aaaaaaaaaaaa  Ready\nmy-box           Ready\nra-short         Ready\n"
            "xra-bbbbbbbbbbbb Ready\nra-0123456789abcd Ready\n")

    def runner(self):
        r = F.FakeRunner()
        base = r.run

        def run(argv, **kw):
            if list(argv[:3]) == ["openshell", "sandbox", "list"]:
                r.calls.append(list(argv))
                return Result(0, self.LIST)
            return base(argv, **kw)
        r.run = run
        r.deleted_names = lambda: [c[3] for c in r.calls if c[:3] == ["openshell", "sandbox", "delete"]]
        return r

    def test_deletes_only_our_idle_sandboxes(self):
        r = self.runner()
        w = self.watcher([])
        w.deps.runner = r
        w.deps.live.add("ra-0123456789ab")  # in flight in this process
        w.tick()
        self.assertEqual(r.deleted_names(), ["ra-aaaaaaaaaaaa"])
        self.assertTrue(all(n.startswith("ra-") for n in r.deleted_names()))

    def test_runs_at_start_and_every_n_ticks(self):
        r = self.runner()
        w = self.watcher([])
        w.reap_every = 3
        w.deps.runner = r
        for _ in range(7):
            w.tick()
        self.assertEqual(len(r.deleted_names()), 3 * 2)  # ticks 0, 3, 6; two idle names each (the fake lists the same names every time)

    def test_keep_sandbox_disables_it(self):
        r = self.runner()
        w = self.watcher([])
        w.cfg.keep_sandbox = True
        w.deps.runner = r
        w.tick()
        self.assertEqual(r.deleted_names(), [])

    def test_a_review_in_flight_is_protected_through_run_review(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        cfg, deps, log, buf, runner, poster = F.build(tmp)
        seen = []
        orig = runner.run

        def run(argv, **kw):
            if list(argv[:3]) == ["openshell", "sandbox", "upload"]:
                seen.append(set(deps.live))
            return orig(argv, **kw)
        runner.run = run
        out = run_review(cfg, deps, F.URL, log)
        self.assertTrue(out.ok, buf.getvalue())
        from orchestrator.run import sandbox_name
        self.assertEqual(seen[0], {sandbox_name("o/r", 7, F.SHA)})
        self.assertEqual(deps.live, set())  # released after the delete

    def test_listing_parser_is_defensive(self):
        from orchestrator.sandbox import own_sandboxes
        esc = chr(27)
        self.assertEqual(own_sandboxes(f"{esc}[1mra-0123456789ab{esc}[0m\nra-0123456789ab\nfoo ra-ffffffffffff bar"), ["ra-0123456789ab", "ra-ffffffffffff"])
        self.assertEqual(own_sandboxes(""), [])
        self.assertEqual(own_sandboxes("ra-0123456789AB myra-0123456789ab ra-0123456789ab-x"), [])


class Endpoint(W.Base):
    def test_metrics_served_next_to_healthz(self):
        self.gh.set(1, labels=[P + "ready"])
        self.outcomes[1] = Outcome(True, head_sha="s1", posted=True, counts={"suggestion": 1})
        w = self.watcher([W.U % 1])
        w.tick()
        srv = serve_health(w, 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        with urllib.request.urlopen(url + "/metrics", timeout=5) as r:
            body = r.read().decode()
            self.assertEqual(r.status, 200)
            self.assertTrue(r.headers["Content-Type"].startswith("text/plain; version=0.0.4"))
        for n in DESIGN:
            self.assertIn(f"# TYPE {n} ", body)
        self.assertIn('autoreview_prs{state="ready",repo="o/r"} 1', body)
        self.assertIn("autoreview_reviews_in_flight 0", body)
        self.assertIn("autoreview_last_poll_success_timestamp_seconds ", body)
        self.assertRegex(body, r"autoreview_queue_wait_seconds_count 1")
        with urllib.request.urlopen(url + "/healthz", timeout=5) as r:
            self.assertEqual(r.status, 200)

    def test_poll_success_is_the_worklist_read_a_pr_read_failure_is_counted_apart(self):
        # round 2 (I2): one unreadable PR no longer freezes the gauge; it has its own counter
        self.gh.set(1)
        self.gh.fail.add(1)
        w = self.watcher([W.U % 1])
        w.tick()
        out = w.metrics.render()
        self.assertIn("\nautoreview_last_poll_success_timestamp_seconds ", out)
        self.assertIn('autoreview_pr_read_failures_total{step="clone",reason="github_api_error"} 1', out)

    def test_shutdown_abandon_is_logged_not_counted(self):
        self.gh.set(1)
        w = self.watcher([W.U % 1])
        w.metrics.set_repos(["o/r"])
        w.inflight["o/r#1"] = None
        ticks = iter(range(0, 1000, 10))
        w.clock = lambda: next(ticks)
        w.stop.set()
        w.run_forever()
        self.assertNotIn('result="cancelled"', w.metrics.render())  # PR18 round 4 I1: the process exits before a scrape could read it
        self.assertEqual(len(self.msgs("exiting with reviews running")), 1)


if __name__ == "__main__":
    unittest.main()
