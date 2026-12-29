"""Prometheus text exposition, stdlib only. The names, types and label sets are the design's Observability table, nothing else.

Every label value is from a closed set: `repo` is the worklist's repos (anything else is `other`), `reason` is errors.REASONS (anything else
is `other`), and state / result / step / severity / resource are fixed enums (a value outside them is a programming error: ValueError, or
swallowed and logged-by-test when `strict` is off, so a metrics bug can never change a review's outcome)."""
import threading
import time

from .errors import REASONS, STEPS
from .github import STATES

RESULTS = ("posted", "failed", "cancelled")
REQUEST_RESULTS = ("requested", "failed")
READY_RESULTS = ("marked", "failed")
PERMIT_RESULTS = ("consumed", "failed")
REAP_KINDS = ("gateway", "cr")
REAP_RESULTS = ("deleted", "failed", "dry_run", "skipped")
SEVERITIES = ("critical", "important", "suggestion", "needs-review")
# The `X-RateLimit-Resource` values GitHub documents; anything else is `other`.
RESOURCES = ("core", "search", "graphql", "code_search", "integration_manifest", "source_import", "code_scanning_upload",
             "actions_runner_registration", "scim", "dependency_snapshots", "code_scanning_autofix", "other")
REVIEW_STEPS = tuple(s for s in STEPS if s not in ("deadline", "search"))  # a step with a duration; `deadline` and `search` are only failure steps
# claude_turn_* label sets (turns.py records them; an unknown model or window is `other`)
TURN_SOURCES = ("probe", "review")
TURN_MODELS = ("haiku", "sonnet", "opus", "other")
TURN_TYPES = ("input", "output", "cache_read", "cache_creation")
TURN_WINDOWS = ("five_hour", "seven_day", "other")
TURN_SKIPS = ("reset", "negative", "no_result", "no_windows", "no_output", "no_costs")
SLOW = (10, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200)
CREATE = (1, 2, 5, 10, 20, 30, 60, 120, 300, 600)

# name -> (type, help, {label: allowed values or None for repo}, buckets)
SPEC = {
    "autoreview_prs": ("gauge", "Listed pull requests by state label", {"state": STATES, "repo": None}, ()),
    "autoreview_discovered_prs": ("gauge", "Open PRs the search listed (search discovery), by repo", {"repo": None}, ()),
    "autoreview_reviews_total": ("counter", "Reviews by result", {"repo": None, "result": RESULTS}, ()),
    "autoreview_review_failures_total": ("counter", "Failed reviews by step and reason",
                                         {"repo": None, "step": STEPS, "reason": REASONS}, ()),
    "autoreview_review_duration_seconds": ("histogram", "Seconds spent in a review step", {"repo": None, "step": REVIEW_STEPS}, SLOW),
    "autoreview_reviews_in_flight": ("gauge", "Reviews running now", {}, ()),
    "autoreview_queue_wait_seconds": ("histogram", "Seconds from first seen (pending) to reviewing", {}, SLOW),
    "autoreview_mark_ready_total": ("counter", "Draft agent/done PRs marked ready for review after a clean review", {"repo": None, "result": READY_RESULTS}, ()),
    "autoreview_permit_consumed_total": ("counter", "`automated-review` permit labels removed when a review starts", {"repo": None, "result": PERMIT_RESULTS}, ()),
    "autoreview_review_requests_total": ("counter", "Review requests to ORCH_REVIEW_REQUESTED_LOGIN when a review starts", {"repo": None, "result": REQUEST_RESULTS}, ()),
    "autoreview_orphan_reaps_total": ("counter", "Orphaned sandboxes: gateway-known and idle (kind gateway) or a CR with no gateway record (kind cr)", {"kind": REAP_KINDS, "result": REAP_RESULTS}, ()),
    "autoreview_findings_total": ("counter", "Findings in posted reviews", {"repo": None, "severity": SEVERITIES}, ()),
    "autoreview_sandbox_create_seconds": ("histogram", "Seconds to create a sandbox", {}, CREATE),
    "autoreview_last_poll_success_timestamp_seconds": ("gauge", "Unix time of the last tick that read and listed the worklist", {}, ()),
    "autoreview_pr_read_failures_total": ("counter", "Listed pull requests (or their statuses) that could not be read, by step and reason",
                                          {"step": STEPS, "reason": REASONS}, ()),
    "autoreview_pr_reads_skipped_total": ("counter", "Listed pull requests not read this tick because the search showed them unchanged since a stable decision", {}, ()),
    "autoreview_gateway_up": ("gauge", "1 when the OpenShell gateway answered the last check", {}, ()),
    "autoreview_github_rate_limit_remaining": ("gauge", "Requests left, from X-RateLimit-Remaining; one series per allowed owner (its installation token), else other", {"owner": None, "resource": RESOURCES}, ()),
    "autoreview_github_token_expiry_timestamp_seconds": ("gauge", "Unix time the GitHub token expires (header when sent, else ORCH_GITHUB_TOKEN_EXPIRES_AT)", {}, ()),
    "claude_turn_cost_usd_total": ("counter", "Cost reported by Claude turns (result line total_cost_usd / modelUsage)", {"source": TURN_SOURCES, "model": TURN_MODELS}, ()),
    "claude_turn_tokens_total": ("counter", "Tokens reported by Claude turns", {"source": TURN_SOURCES, "model": TURN_MODELS, "type": TURN_TYPES}, ()),
    "claude_turn_quota_delta_ratio_total": ("counter", "Sum of positive utilization change (0..1) between consecutive turns seen by this process",
                                            {"source": TURN_SOURCES, "window": TURN_WINDOWS}, ()),
    "claude_turn_count_total": ("counter", "Claude turns recorded", {"source": TURN_SOURCES}, ()),
    "claude_turn_quota_delta_skipped_total": ("counter", "Quota deltas not computed", {"reason": TURN_SKIPS}, ()),
}
OTHER = "other"


def _esc(v: str) -> str:
    return v.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _fmt(v: float) -> str:
    return repr(float(v)) if v != int(v) or abs(v) > 1e15 else str(int(v))


class Metrics:
    def __init__(self, repos=(), strict=False, owners=()):
        self.lock = threading.Lock()
        self.repos = {r.lower() for r in repos}
        self.strict = strict
        self.owners = {o.lower() for o in owners}  # ORCH_ALLOWED_OWNERS: the only values of the owner label
        self.series = {n: {} for n in SPEC}  # name -> {label values tuple: float | [bucket counts, sum, count]}

    def set_repos(self, repos) -> None:
        with self.lock:
            self.repos = {r.lower() for r in repos}

    def set_owners(self, owners) -> None:
        with self.lock:
            self.owners = {o.lower() for o in owners}

    def _key(self, name: str, labels: dict) -> tuple:
        allowed = SPEC[name][2]
        if set(labels) != set(allowed):
            raise ValueError(f"{name}: labels must be exactly {sorted(allowed)}")
        out = []
        for k, ok in allowed.items():
            v = str(labels[k]).lower() if k == "repo" else str(labels[k])
            if k == "repo":
                v = v if v in self.repos else OTHER
            elif k == "owner":
                v = v.lower() if v.lower() in self.owners else OTHER
            elif k in ("reason", "resource", "model", "window") and v not in ok:
                v = OTHER
            elif v not in ok:
                raise ValueError(f"{name}: {k}={v!r} is outside the closed set")
            out.append(v)
        return tuple(out)

    def _do(self, fn, name, labels, *a):
        try:
            with self.lock:
                fn(self.series[name], self._key(name, labels), name, *a)
        except Exception:  # noqa: BLE001 - metrics must never change a review
            if self.strict:
                raise

    @staticmethod
    def _set(s, k, name, v): s[k] = float(v)

    @staticmethod
    def _add(s, k, name, v): s[k] = s.get(k, 0.0) + v

    @staticmethod
    def _observe(s, k, name, v):
        h = s.setdefault(k, [[0] * len(SPEC[name][3]), 0.0, 0])
        for i, b in enumerate(SPEC[name][3]):
            if v <= b:
                h[0][i] += 1
        h[1] += v
        h[2] += 1

    def set(self, name, value, **labels): self._do(self._set, name, labels, value)
    def inc(self, name, by=1, **labels): self._do(self._add, name, labels, by)
    def observe(self, name, value, **labels): self._do(self._observe, name, labels, max(float(value), 0.0))

    def failure(self, repo, step, reason):
        self.inc("autoreview_review_failures_total", repo=repo, step=step, reason=reason)
        self.inc("autoreview_reviews_total", repo=repo, result="failed")

    def github_headers(self, headers, read: bool = False, owner: str = "") -> None:
        """Rate limit (any response) and token expiry (GET only) from response headers; absent headers emit nothing."""
        try:
            get = lambda n: (headers.get(n) if headers is not None else None)  # noqa: E731
            left = get("X-RateLimit-Remaining")
            if left is not None:
                self.set("autoreview_github_rate_limit_remaining", int(left), owner=owner, resource=(get("X-RateLimit-Resource") or OTHER).lower())
            exp = get("github-authentication-token-expiration") if read else None
            if exp:
                self.set("autoreview_github_token_expiry_timestamp_seconds", parse_expiry(exp))
        except (ValueError, TypeError):
            if self.strict:
                raise

    def render(self, only: str = "") -> str:
        out = []
        with self.lock:
            for name, (kind, help_, labels, buckets) in SPEC.items():
                if not name.startswith(only):
                    continue
                out += [f"# HELP {name} {help_}", f"# TYPE {name} {kind}"]
                for key, v in sorted(self.series[name].items()):
                    base = [f'{k}="{_esc(x)}"' for k, x in zip(labels, key)]
                    lbl = lambda extra=(): "{" + ",".join(base + list(extra)) + "}" if base or extra else ""  # noqa: E731
                    if kind == "histogram":
                        for b, c in zip(buckets, v[0]):
                            out.append(name + "_bucket" + lbl(['le="' + _fmt(b) + '"']) + " " + str(c))
                        out += [name + "_bucket" + lbl(['le="+Inf"']) + " " + str(v[2]), name + "_sum" + lbl() + " " + _fmt(v[1]),
                                name + "_count" + lbl() + " " + str(v[2])]
                    else:
                        out.append(f"{name}{lbl()} {_fmt(v)}")
        return "\n".join(out) + "\n"


def parse_expiry(text: str) -> float:
    """`2026-12-31 12:00:00 UTC` or `... +0000` / `-0500` (the documented form; not verified against fine-grained tokens)."""
    import calendar
    parts = text.strip().split()
    t = calendar.timegm(time.strptime(" ".join(parts[:2]), "%Y-%m-%d %H:%M:%S"))
    if len(parts) > 2 and parts[2][0] in "+-" and len(parts[2]) == 5:
        t -= (1 if parts[2][0] == "+" else -1) * (int(parts[2][1:3]) * 3600 + int(parts[2][3:]) * 60)
    return float(t)


def parse_config_expiry(text: str) -> float:
    """ORCH_GITHUB_TOKEN_EXPIRES_AT: an ISO date (`2027-03-01`, midnight UTC) or an RFC3339 timestamp (`2027-03-01T12:00:00Z`, `...+02:00`;
    no offset = UTC). ValueError when it is neither."""
    from datetime import datetime, timezone
    t = text.strip()
    d = datetime.fromisoformat(t[:-1] + "+00:00" if t[-1:] in "Zz" else t)
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
