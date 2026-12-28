import io
import json
import pathlib
import unittest

from orch_fakes import FakeClock
from orchestrator import quota
from orchestrator.logs import Log
from orchestrator.proc import Result
from orchestrator.scan import Scanner

FIXTURE = (pathlib.Path(__file__).parent / "fixtures" / "quota-probe.jsonl").read_text(encoding="utf-8")  # a real probe, ids scrubbed, result line trimmed


def event(windows, **info):
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": windows, **info}}) + "\n"


def win(u=0.5, r=1798434000, status="allowed"):
    return {"utilization": u, "resetsAt": r, "status": status}


class Runner:
    """openshell list / create / delete / exec. `outputs` is what successive probe execs return (Result)."""

    def __init__(self, outputs, create_ok=True, listing=""):
        self.outputs, self.create_ok, self.listing, self.calls = list(outputs), create_ok, listing, []

    def run(self, argv, *, timeout, env=None, cwd=None):
        argv = [str(a) for a in argv]
        self.calls.append(argv)
        verb = argv[2] if len(argv) > 2 else ""
        if verb == "list":
            return Result(0, self.listing)
        if verb == "create":
            return Result(0) if self.create_ok else Result(1, "", "boom")
        if verb == "delete":
            return Result(0)
        if verb == "exec":
            return self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        return Result(1, "", "unexpected")

    def count(self, verb):
        return sum(1 for c in self.calls if c[2:3] == [verb])


def poller(runner):
    names = iter(f"rq-{i:012x}" for i in range(1, 99))
    buf = io.StringIO()
    p = quota.Poller(runner, Log(Scanner(), buf), Scanner(), "img", "prov", "pol.yaml", "gw", 600, 90, wall=lambda: 1234.0, clock=FakeClock(), make_name=lambda: next(names))
    return p, buf


class ParseTests(unittest.TestCase):
    def test_real_fixture(self):
        windows, _ = quota.parse(FIXTURE)
        self.assertEqual(windows["five_hour"], (0.06, 1798434000.0, "allowed"))
        self.assertEqual(windows["seven_day"], (0.27, 1798916400.0, "allowed"))

    def test_event_read_even_when_the_result_is_an_error(self):
        text = event({"five_hour": win(1.0, status="rejected")}) + json.dumps({"type": "result", "is_error": True}) + "\n"
        self.assertEqual(quota.parse(text)[0]["five_hour"][2], "rejected")

    def test_missing_event(self):
        for text in ("", "not json\n", '{"type":"result","is_error":true}\n'):
            with self.assertRaises(quota.PollError) as c:
                quota.parse(text)
            self.assertEqual(c.exception.reason, "no_event")

    def test_event_without_usable_windows(self):
        for w in ({}, None, {"five_hour": {"utilization": "x", "resetsAt": 1}}, {"a": {"utilization": True, "resetsAt": 1}}, {"a": {"utilization": float("nan"), "resetsAt": 1}}):
            with self.assertRaises(quota.PollError) as c:
                quota.parse(event(w))
            self.assertEqual(c.exception.reason, "no_windows")

    def test_names_are_sanitized_and_capped(self):
        windows, _ = quota.parse(event({"Weekly Fable!": win(), **{f"w{i:02d}": win() for i in range(30)}}))
        self.assertEqual(len(windows), quota.MAX_WINDOWS)
        self.assertEqual(quota.window_name('Weekly "Fable"\n'), "weekly__fable__")
        self.assertEqual(quota.window_name(""), "unknown")


class PollerTests(unittest.TestCase):
    def test_success_renders_the_spec_names(self):
        p, _ = poller(Runner([Result(0, FIXTURE)]))
        self.assertTrue(p.tick())
        text = p.metrics.render()
        for line in ('claude_quota_utilization_ratio{window="five_hour"} 0.06', 'claude_quota_resets_timestamp_seconds{window="seven_day"} 1798916400',
                     'claude_quota_status{window="five_hour",state="allowed"} 1', 'claude_quota_status{window="five_hour",state="rejected"} 0',
                     'claude_quota_collections_total{source="probe"} 1', 'claude_quota_collection_failures_total{reason="no_event"} 0',
                     "claude_quota_last_collection_timestamp_seconds 1234"):
            self.assertIn(line + "\n", text)

    def test_unknown_status_is_all_zero_and_logged_once(self):
        p, buf = poller(Runner([Result(0, event({"five_hour": win(status="throttled")}))]))
        p.tick(), p.tick()
        text = p.metrics.render()
        self.assertEqual(sum(f'window="five_hour",state="{s}"}} 0' in text for s in quota.STATES), 3)
        self.assertEqual(buf.getvalue().count("status not seen before"), 1)
        self.assertNotIn('state="throttled"', text)

    def test_vanished_window_is_dropped_and_failure_keeps_values(self):
        p, _ = poller(Runner([Result(0, event({"five_hour": win(), "seven_day": win()})), Result(0, event({"seven_day": win(0.9)})), Result(0, "garbage\n")]))
        p.tick()
        p.tick()
        self.assertNotIn("five_hour", p.metrics.render())
        self.assertFalse(p.tick())
        text = p.metrics.render()
        self.assertIn('claude_quota_utilization_ratio{window="seven_day"} 0.9', text)
        self.assertIn('claude_quota_collection_failures_total{reason="no_event"} 1', text)
        self.assertIn('claude_quota_collections_total{source="probe"} 2', text)

    def test_no_series_before_first_success(self):
        text = poller(Runner([Result(0, "")]))[0].metrics.render()
        self.assertFalse([ln for ln in text.splitlines() if ln.startswith("claude_quota_last_collection_timestamp_seconds")])
        self.assertNotIn("claude_quota_utilization_ratio{", text)

    def test_sandbox_is_kept_between_polls(self):
        r = Runner([Result(0, FIXTURE)])
        p, _ = poller(r)
        p.tick(), p.tick()
        self.assertEqual((r.count("create"), r.count("exec")), (1, 2))
        self.assertTrue(all(c[c.index("-n") + 1].startswith("rq-") for c in r.calls if c[2:3] == ["exec"]))

    def test_exec_failure_recreates_the_sandbox(self):
        r = Runner([Result(1, "", "sandbox not found"), Result(0, FIXTURE)])
        p, _ = poller(r)
        self.assertFalse(p.tick())
        self.assertIsNone(p.sandbox)
        self.assertTrue(p.tick())
        self.assertEqual(r.count("create"), 2)
        self.assertIn('claude_quota_collection_failures_total{reason="exec_failed"} 1', p.metrics.render())

    def test_exec_timeout_recreates_and_create_failure_counts(self):
        r = Runner([Result(-1, "", "", True)])
        p, _ = poller(r)
        p.tick()
        self.assertIn('reason="exec_timeout"} 1', p.metrics.render())
        r.create_ok = False
        p.tick()
        self.assertIn('reason="sandbox_create_failed"} 1', p.metrics.render())

    def test_nonzero_claude_exit_does_not_matter(self):
        # the probe script ends in `true`, so the exec rc is 0 even when claude failed; the event is still read
        p, _ = poller(Runner([Result(0, event({"five_hour": win(1.0, status="rejected")}) + '{"type":"result","is_error":true}\n')]))
        self.assertTrue(p.tick())

    def test_no_event_logs_the_probe_output(self):
        p, buf = poller(Runner([Result(0, "Error: not logged in")]))
        self.assertFalse(p.tick())
        self.assertIn("not logged in", buf.getvalue())

    def test_failed_sandbox_list_is_logged(self):
        class BadList(Runner):
            def run(self, argv, **kw):
                if [str(a) for a in argv][2:3] == ["list"]:
                    return Result(1, "", "gateway down")
                return super().run(argv, **kw)
        p, buf = poller(BadList([Result(0, FIXTURE)]))
        p.reap()
        self.assertIn("quota sandbox list failed", buf.getvalue())
        self.assertIn("gateway down", buf.getvalue())

    def test_unexpected_error_logs_message_and_traceback(self):
        p, buf = poller(Runner([Result(0, FIXTURE)]))
        def boom():
            raise KeyError("secret-free-detail")
        p._probe = boom
        self.assertFalse(p.tick())
        self.assertIn("KeyError", buf.getvalue())
        self.assertIn("secret-free-detail", buf.getvalue())
        self.assertIn("boom", buf.getvalue())  # traceback tail names the raising function

    def test_failing_delete_in_drop_does_not_kill_the_loop(self):
        class Down(Runner):
            down = False

            def run(self, argv, **kw):
                if self.down:
                    raise OSError("openshell missing")
                return super().run(argv, **kw)
        r = Down([Result(0, FIXTURE)])
        p, buf = poller(r)
        self.assertTrue(p.tick())
        r.down = True
        self.assertFalse(p.tick())  # exec raises, the catch-all drops, the delete raises too
        self.assertIsNone(p.sandbox)
        self.assertIn("quota sandbox drop failed", buf.getvalue())

    def test_unhashable_status_does_not_kill_the_loop(self):
        p, buf = poller(Runner([Result(0, event({"five_hour": win(status=["x"]), "seven_day": win(status={"a": 1})}))]))
        self.assertTrue(p.tick())
        self.assertIn("status not seen before", buf.getvalue())
        self.assertIn('claude_quota_utilization_ratio{window="five_hour"}', p.metrics.render())

    def test_reap_deletes_only_rq_sandboxes(self):
        listing = "rq-0123456789ab  Ready\nrw-0123456789ab  Ready\nra-0123456789ab Ready\nrq-xyz\n"
        r = Runner([Result(0, FIXTURE)], listing=listing)
        poller(r)[0].tick()
        deleted = [c[3] for c in r.calls if c[2:3] == ["delete"]]
        self.assertEqual(deleted[0], "rq-0123456789ab")  # the rest is create()'s cleanup of its own fresh name
        self.assertTrue(all(d.startswith("rq-") for d in deleted))

    def test_names_never_match_the_review_reaper(self):
        from orchestrator.sandbox import NAME_PREFIX, WATCH_PREFIX, own_sandboxes
        name = poller(Runner([Result(0)]))[0].make_name()
        self.assertEqual(own_sandboxes(name, WATCH_PREFIX) + own_sandboxes(name, NAME_PREFIX), [])

    def test_stop_deletes_the_sandbox(self):
        r = Runner([Result(0, FIXTURE)])
        p, _ = poller(r)
        p.stop.set()
        p.tick()
        self.assertEqual(p.run_forever(), 0)
        self.assertEqual(r.count("delete"), 1 + 1)  # the leftover cleanup of create(), then the stop


if __name__ == "__main__":
    unittest.main()
