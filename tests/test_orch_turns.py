import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from orchestrator import metrics as M
from orchestrator import turns
from orchestrator.logs import Log
from orchestrator.scan import Scanner

HAIKU = "claude-haiku-5-5"


def ev(five=0.5, reset=1000, seven=0.2):
    w = {"five_hour": {"utilization": five, "resetsAt": reset, "status": "allowed"}, "seven_day": {"utilization": seven, "resetsAt": 9000, "status": "allowed"}}
    return json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": w}}) + "\n"


RESULT = json.dumps({"type": "result", "total_cost_usd": 0.005, "usage": {"input_tokens": 2, "output_tokens": 252, "cache_read_input_tokens": 10, "cache_creation_input_tokens": 20},
                     "modelUsage": {HAIKU: {"inputTokens": 2, "outputTokens": 252, "cacheReadInputTokens": 10, "cacheCreationInputTokens": 20, "costUSD": 0.005}}}) + "\n"


def setup():
    m = M.Metrics(strict=True)
    buf = io.StringIO()
    return m, turns.Tracker(m), Log(Scanner(), buf), buf


def val(m, name, **labels):
    return m.series[name].get(m._key(name, labels), 0.0)


def rec(t, source, text, log):
    t.record_stream(source, text, log)


class Turns(unittest.TestCase):
    def test_result_line_parsed(self):
        (win, models), = turns.parse_turns(ev() + RESULT)
        self.assertEqual(models["haiku"], {"cost": 0.005, "input": 2.0, "output": 252.0, "cache_read": 10.0, "cache_creation": 20.0})
        self.assertEqual(win["five_hour"][0], 0.5)

    def test_metrics_and_log_line(self):
        m, t, log, buf = setup()
        rec(t, "probe", ev() + RESULT, log)
        self.assertEqual(val(m, "claude_turn_cost_usd_total", source="probe", model="haiku"), 0.005)
        self.assertEqual(val(m, "claude_turn_tokens_total", source="probe", model="haiku", type="output"), 252)
        self.assertEqual(val(m, "claude_turn_count_total", source="probe"), 1)
        rec_ = json.loads(buf.getvalue().splitlines()[0])
        self.assertEqual((rec_["msg"], rec_["source"], rec_["utilization"]["five_hour"]), ("turn quota", "probe", 0.5))

    def test_delta_across_sources(self):
        m, t, log, _ = setup()
        rec(t, "probe", ev(0.5) + RESULT, log)
        rec(t, "review", ev(0.62) + RESULT, log)
        self.assertAlmostEqual(val(m, "claude_turn_quota_delta_ratio_total", source="review", window="five_hour"), 0.12)
        self.assertEqual(val(m, "claude_turn_quota_delta_ratio_total", source="probe", window="five_hour"), 0)  # the first sight is a baseline

    def test_skip_on_reset(self):
        m, t, log, _ = setup()
        rec(t, "probe", ev(0.9, 1000) + RESULT, log)
        rec(t, "probe", ev(0.01, 2000) + RESULT, log)
        self.assertEqual(val(m, "claude_turn_quota_delta_skipped_total", reason="reset"), 1)
        self.assertEqual(val(m, "claude_turn_quota_delta_ratio_total", source="probe", window="five_hour"), 0)

    def test_skip_on_negative(self):
        m, t, log, _ = setup()
        rec(t, "probe", ev(0.5) + RESULT, log)
        rec(t, "probe", ev(0.4) + RESULT, log)
        self.assertEqual(val(m, "claude_turn_quota_delta_skipped_total", reason="negative"), 1)
        rec(t, "probe", ev(0.45) + RESULT, log)  # the lower value is the new baseline
        self.assertAlmostEqual(val(m, "claude_turn_quota_delta_ratio_total", source="probe", window="five_hour"), 0.05)

    def test_missing_result_line_is_counted_not_a_crash(self):
        m, t, log, _ = setup()
        rec(t, "probe", ev(), log)
        self.assertEqual(val(m, "claude_turn_quota_delta_skipped_total", reason="no_result"), 1)
        self.assertEqual(val(m, "claude_turn_count_total", source="probe"), 1)
        rec(t, "probe", "garbage\n{not json\n", log)  # nothing parseable: nothing recorded

    def test_result_without_event(self):
        m, t, log, _ = setup()
        rec(t, "review", RESULT, log)
        self.assertEqual(val(m, "claude_turn_quota_delta_skipped_total", reason="no_windows"), 1)
        self.assertEqual(val(m, "claude_turn_cost_usd_total", source="review", model="haiku"), 0.005)

    def test_review_outputs_and_costs_json(self):
        m, t, log, _ = setup()
        d = Path(tempfile.mkdtemp())
        (d / "turns.jsonl").write_text(ev() + RESULT, encoding="utf-8")
        (d / "costs.json").write_text(json.dumps({"entries": [{"model": "sonnet", "cost_usd": 1.5, "token_usage": {"output_tokens": 100, "input_tokens": 5}}]}), encoding="utf-8")
        t.record_review(d, log)
        self.assertEqual(val(m, "claude_turn_cost_usd_total", source="review", model="sonnet"), 1.5)
        self.assertEqual(val(m, "claude_turn_count_total", source="review"), 1)  # the costs.json ledger is not a turn
        self.assertEqual(val(m, "claude_turn_quota_delta_skipped_total", reason="no_windows"), 0)
        t.record_review(d / "nope", log)  # absent files: fine

    def test_probe_render_only_turn_metrics(self):
        m, t, log, _ = setup()
        rec(t, "probe", ev() + RESULT, log)
        text = m.render("claude_turn_")
        self.assertIn('claude_turn_count_total{source="probe"} 1', text)
        self.assertNotIn("autoreview_", text)

    def test_non_finite_and_absurd_values_ignored(self):
        m, t, log, _ = setup()
        models = turns.models_of_costs('{"entries":[{"model":"sonnet","cost_usd":1e999,"token_usage":{"output_tokens":1e308}},{"model":"sonnet","cost_usd":1e308}]}')
        self.assertEqual(models["sonnet"]["cost"], 0.0)
        t.record("review", None, models, log)
        self.assertIn("claude_turn_cost_usd_total", m.render())  # render does not raise

    def test_nothing_came_back_is_counted(self):
        m, t, log, _ = setup()
        t.record_review(Path(tempfile.mkdtemp()), log)
        self.assertEqual(val(m, "claude_turn_quota_delta_skipped_total", reason="no_output"), 1)

    def test_recipe_jq_filter_keeps_result_and_windows_only(self):
        jq = shutil.which("jq")
        if not jq:
            self.skipTest("jq not installed")
        src = (Path(__file__).resolve().parents[1] / "sandbox" / "recipe.sh").read_text(encoding="utf-8")
        flt = re.search(r"^TURNS_JQ='(.*?)'$", src, re.S | re.M).group(1)
        prompt = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "SECRET PR TEXT"}]}}) + "\n"
        result = json.dumps({**json.loads(RESULT), "result": "SECRET ANSWER"}) + "\n"
        out = subprocess.run([jq, "-c", flt], input=prompt + ev() + result, capture_output=True, text=True, timeout=30, check=True).stdout
        self.assertNotIn("SECRET", out)
        (win, models), = turns.parse_turns(out)
        self.assertEqual(win["five_hour"][0], 0.5)
        self.assertAlmostEqual(models[next(iter(models))]["cost"], 0.005)

    def test_turns_are_fetched_after_the_review_deadline(self):
        import orch_fakes as F
        from orchestrator.deadline import Deadline
        from orchestrator.sandbox import Sandbox
        clock = F.FakeClock()
        runner = F.FakeRunner(turns_tar=F.make_tar({"turns.jsonl": ev() + RESULT}))
        box = Sandbox(runner, Log(Scanner(), io.StringIO()), Scanner(), Deadline(100, clock), "n", "i", "p", "q")
        clock.t += 1000  # the review ran out of time: a capped exec would raise before running
        self.assertTrue(box.fetch_turns())
        self.assertTrue(any("turns.jsonl costs.json" in " ".join(c) for c in runner.calls))

    def test_window_names_are_capped_process_wide(self):
        from orchestrator.quota import MAX_WINDOWS
        m, t, log, buf = setup()
        for i in range(2):
            t.record("probe", {f"w{n}": (0.1 * (i + 1), 5, "allowed") for n in range(MAX_WINDOWS + 5)}, None, log)
        self.assertEqual(len(t.last), MAX_WINDOWS)
        self.assertEqual(buf.getvalue().count("window dropped"), 1)
        self.assertNotIn("w20", m.render("claude_turn_"))

    def test_unreadable_costs_json_is_counted_and_logged(self):
        m, t, log, buf = setup()
        d = Path(tempfile.mkdtemp())
        (d / "costs.json").write_text("{not json", encoding="utf-8")
        self.assertIsNone(turns.models_of_costs("{not json"))
        t.record_review(d, log)
        self.assertEqual(val(m, "claude_turn_quota_delta_skipped_total", reason="no_costs"), 1)
        self.assertIn("turn costs unreadable", buf.getvalue())

    def test_failed_turns_fetch_is_logged(self):
        import orch_fakes as F
        from orchestrator.deadline import Deadline
        from orchestrator.sandbox import Sandbox

        class Broken(F.FakeRunner):
            def run(self, argv, *, timeout, env=None, cwd=None):
                if "turns.jsonl costs.json" in " ".join(str(a) for a in argv):
                    return F.Result(1, "", "boom")
                return super().run(argv, timeout=timeout, env=env, cwd=cwd)

        buf = io.StringIO()
        box = Sandbox(Broken(), Log(Scanner(), buf), Scanner(), Deadline(100, F.FakeClock()), "n", "i", "p", "q")
        self.assertEqual(box.fetch_turns(), b"")
        self.assertIn("turn data not fetched", buf.getvalue())

    def test_recipe_saves_costs_on_every_exit(self):
        src = (Path(__file__).resolve().parents[1] / "sandbox" / "recipe.sh").read_text(encoding="utf-8")
        trap = src.index("trap save_costs EXIT")
        first_die = min(i for i in (src.find(" die ", src.index("die() {") + 10), src.find("|| die", src.index("die() {") + 10)) if i >= 0)
        self.assertLess(trap, first_die)  # installed before the first step that can die

    def test_every_turn_metric_is_in_the_design_table(self):
        design = (Path(__file__).parent.parent / "docs" / "design-k3s-orchestrator.md").read_text(encoding="utf-8")
        for n in (n for n in M.SPEC if n.startswith("claude_turn_")):
            self.assertIn(f"| `{n}` |", design)


if __name__ == "__main__":
    unittest.main()
