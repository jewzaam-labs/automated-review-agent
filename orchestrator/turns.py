"""Cost and quota per Claude invocation. Fed only by what our own turns report: the `result` line (usage, cost) and the last `rate_limit_event`
(utilization per window) of a `claude -p --output-format stream-json --verbose` run, plus the review plugin's costs.json. No OTel, no account-wide view.

`Tracker` keeps one process-wide "last seen utilization per window"; a record's delta is its utilization minus the last one seen from ANY source in
this process. The weekday x hour bucketing is done at query time (docs: design, Observability)."""
import json
import math
import threading
from pathlib import Path

from .metrics import TURN_MODELS, TURN_TYPES
from .quota import MAX_WINDOWS, PollError, windows_of

FAMILIES, TYPES = TURN_MODELS, TURN_TYPES
_RESULT = {"input": "inputTokens", "output": "outputTokens", "cache_read": "cacheReadInputTokens", "cache_creation": "cacheCreationInputTokens"}
_USAGE = {"input": "input_tokens", "output": "output_tokens", "cache_read": "cache_read_input_tokens", "cache_creation": "cache_creation_input_tokens"}


def family(model) -> str:
    m = str(model).lower()
    return next((f for f in FAMILIES[:3] if f in m), "other")


MAX_VALUE = 1e12  # untrusted sandbox numbers: a non-finite or absurd value would poison a counter (and break the render) for good


def _n(v) -> float:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= MAX_VALUE else 0.0


def _add(models: dict, model, cost, tokens: dict) -> None:
    m = models.setdefault(family(model), {"cost": 0.0, **{t: 0.0 for t in TYPES}})
    m["cost"] += _n(cost)
    for t in TYPES:
        m[t] += _n(tokens.get(t))


def models_of_result(d: dict) -> dict:
    """{family: {cost, input, output, cache_read, cache_creation}} from a result line: `modelUsage` per model, else `usage` + `total_cost_usd` as `other`."""
    models, mu = {}, d.get("modelUsage")
    if isinstance(mu, dict) and mu:
        for model, u in mu.items():
            if isinstance(u, dict):
                _add(models, model, u.get("costUSD"), {t: u.get(k) for t, k in _RESULT.items()})
    elif isinstance(d.get("usage"), dict) or "total_cost_usd" in d:
        u = d.get("usage") if isinstance(d.get("usage"), dict) else {}
        _add(models, "", d.get("total_cost_usd"), {t: u.get(k) for t, k in _USAGE.items()})
    return models


def models_of_costs(text: str):
    """The review plugin's .tmp-review/costs.json (`entries`: model, cost_usd, token_usage). None when unreadable."""
    models = {}
    try:
        for e in json.loads(text).get("entries", []):
            u = e.get("token_usage") if isinstance(e.get("token_usage"), dict) else {}
            _add(models, e.get("model", ""), e.get("cost_usd"), {t: u.get(k) for t, k in _USAGE.items()})
    except (ValueError, AttributeError, TypeError):
        return None
    return models


def parse_turns(text: str) -> list:
    """[(windows or None, models or None)], one per `result` line, in order: the windows of the last `rate_limit_event` since the previous result.
    Trailing events with no result line (a killed run) give one (windows, None)."""
    out, win = [], None
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        t = d.get("type") if isinstance(d, dict) else None
        if t == "rate_limit_event":
            try:
                win = windows_of(d)[0]
            except PollError:
                win = None
        elif t == "result":
            out.append((win, models_of_result(d) or None))
            win = None
    if win is not None:
        out.append((win, None))
    return out


class Tracker:
    def __init__(self, metrics):
        self.metrics, self.lock, self.last, self.capped = metrics, threading.Lock(), {}, False  # last: window -> (utilization, resetsAt)

    def record_review(self, out_dir, log) -> None:
        """turns.jsonl (the recipe's own claude runs) and costs.json (the plugin's agents) from the extracted outputs. Never raises: a review's outcome is not metrics'."""
        try:
            f = Path(out_dir) / "turns.jsonl"
            if not f.is_file() and not (Path(out_dir) / "costs.json").is_file():
                self.metrics.inc("claude_turn_quota_delta_skipped_total", reason="no_output")  # nothing came back (old image, early failure, unreachable sandbox)
            if f.is_file():
                self.record_stream("review", f.read_text(encoding="utf-8", errors="replace"), log)
            c = Path(out_dir) / "costs.json"
            if c.is_file():
                models = models_of_costs(c.read_text(encoding="utf-8", errors="replace"))
                if models is None:  # the plugin agents are most of a review's spend: say so when it is lost
                    log.warning("turn costs unreadable", step="collect", detail="costs.json is not valid")
                    self.metrics.inc("claude_turn_quota_delta_skipped_total", reason="no_costs")
                self.record("review", None, models or None, log, ledger=True)
        except Exception as e:  # noqa: BLE001
            log.warning("turn quota not recorded", detail=f"{type(e).__name__}: {e}")

    def record_stream(self, source: str, text: str, log, **ctx) -> None:
        for windows, models in parse_turns(text):
            self.record(source, windows, models, log, **ctx)

    def record(self, source: str, windows, models, log, ledger: bool = False, **ctx) -> None:
        """ledger: the plugin's costs.json, cost only. It is not a turn and never has windows, so it adds to neither the turn count nor the skips."""
        m, deltas, skips, kept = self.metrics, {}, [], {}
        with self.lock:
            for name, (u, r, _) in (windows or {}).items():
                if name not in self.last and len(self.last) >= MAX_WINDOWS:  # sandbox-supplied names: bound the keys and the label values
                    if not self.capped:
                        self.capped = True
                        log.warning("turn quota window dropped", detail=f"more than {MAX_WINDOWS} distinct window names")
                    continue
                kept[name] = (u, r, _)
                prev, self.last[name] = self.last.get(name), (u, r)
                if prev is None:
                    continue  # the first sight of a window is a baseline, not a skip
                if prev[1] != r:
                    skips.append("reset")
                elif u < prev[0]:
                    skips.append("negative")
                else:
                    deltas[name] = u - prev[0]
        if not ledger:
            skips += ["no_windows"] * (not windows) + ["no_result"] * (not models)
            m.inc("claude_turn_count_total", source=source)
        for fam, v in (models or {}).items():
            m.inc("claude_turn_cost_usd_total", v["cost"], source=source, model=fam)
            for t in TYPES:
                m.inc("claude_turn_tokens_total", v[t], source=source, model=fam, type=t)
        for name, d in deltas.items():
            m.inc("claude_turn_quota_delta_ratio_total", d, source=source, window=name)
        for s in skips:
            m.inc("claude_turn_quota_delta_skipped_total", reason=s)
        log.info("turn quota", source=source, models=models or None, cost_usd=round(sum(v["cost"] for v in (models or {}).values()), 6) if models else None,
                 utilization={n: round(w[0], 4) for n, w in kept.items()} or None, delta={n: round(d, 4) for n, d in deltas.items()} or None,
                 skipped=skips or None, **ctx)
