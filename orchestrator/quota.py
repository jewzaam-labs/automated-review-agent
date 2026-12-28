"""Claude quota poller (`python -m orchestrator --quota`): one long-lived sandbox, a haiku probe every QUOTA_INTERVAL_S, Prometheus metrics.

Source: the `rate_limit_event` line of `claude -p ok --model haiku --max-turns 1 --output-format stream-json --verbose` (docs: design
"Claude quota metrics", Source B). The real token lives in the OpenShell gateway, so the probe must run in a sandbox of provider OPENSHELL_PROVIDER.
The sandbox is named `rq-<12 hex>`: neither the watcher's `rw-` reaper nor a one-shot's `ra-` cleanup can match it (own_sandboxes needs the exact prefix).
`window` is an open label (what Anthropic reports can change), so metrics.py's closed-set SPEC is not used: a small renderer lives here."""
import json
import math
import re
import secrets
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .deadline import Deadline
from .errors import StepError
from .metrics import _esc, _fmt
from .sandbox import SBX_ENV, Sandbox, own_sandboxes
from .scan import tail_lines

PREFIX = "rq-"
STATES = ("allowed", "allowed_warning", "rejected")  # the statuses seen so far; anything else exports all zeros and is logged
REASONS = ("sandbox_create_failed", "exec_failed", "exec_timeout", "no_event", "no_windows", "other")
MAX_WINDOWS = 16
PROBE = "mkdir -p /tmp/home/.claude; claude -p ok --model haiku --max-turns 1 --output-format stream-json --verbose; true"  # `true`: at the limit claude exits non-zero but may still emit the event
FOREVER = 10 * 365 * 86400.0  # the Sandbox's Deadline: the sandbox lives until it fails or the process ends


class PollError(Exception):
    def __init__(self, reason: str, detail: str = "", tail=()):
        super().__init__(f"{reason}: {detail}")
        self.reason, self.detail, self.tail = reason, detail, list(tail)


def window_name(raw) -> str:
    return re.sub(r"[^a-z0-9_]", "_", str(raw).lower())[:40] or "unknown"


def _num(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 else None


def parse(stdout: str):
    """-> (windows {name: (utilization, resets_at, status)}, event shape for logging). Independent of the result line's is_error: only the
    last `rate_limit_event` counts. Raises PollError(no_event | no_windows)."""
    event = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("type") == "rate_limit_event":
            event = d
    if event is None:
        raise PollError("no_event", "no rate_limit_event line in the probe output")
    return windows_of(event)


def windows_of(event: dict):
    """One rate_limit_event -> (windows, shape). Raises PollError(no_windows)."""
    info = event.get("rate_limit_info")
    shape = {"event_keys": sorted(event)[:20], "info_keys": sorted(info)[:20] if isinstance(info, dict) else None,
             "info_status": str(info.get("status"))[:40] if isinstance(info, dict) else None}
    uw = info.get("unifiedWindows") if isinstance(info, dict) else None
    windows = {}
    for raw, w in (uw.items() if isinstance(uw, dict) else ()):
        if not isinstance(w, dict) or _num(w.get("utilization")) is None or _num(w.get("resetsAt")) is None:
            continue
        windows[window_name(raw)] = (_num(w["utilization"]), _num(w["resetsAt"]), w.get("status"))
    if not windows:
        raise PollError("no_windows", "the event has no usable unifiedWindows", [json.dumps(shape)])
    return dict(sorted(windows.items())[:MAX_WINDOWS]), shape


class QuotaMetrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.windows, self.last, self.collections = {}, None, 0
        self.failures = {r: 0 for r in REASONS}

    def success(self, windows, now: float) -> None:
        with self.lock:
            self.windows, self.last, self.collections = windows, now, self.collections + 1  # exactly the latest poll's windows: vanished ones drop

    def failure(self, reason: str) -> None:
        with self.lock:
            self.failures[reason if reason in REASONS else "other"] += 1

    def render(self) -> str:
        with self.lock:
            w = self.windows
            out = ["# HELP claude_quota_utilization_ratio Used fraction of a Claude rate-limit window (0..1)", "# TYPE claude_quota_utilization_ratio gauge"]
            out += [f'claude_quota_utilization_ratio{{window="{_esc(n)}"}} {_fmt(v[0])}' for n, v in w.items()]
            out += ["# HELP claude_quota_resets_timestamp_seconds Unix time the window resets", "# TYPE claude_quota_resets_timestamp_seconds gauge"]
            out += [f'claude_quota_resets_timestamp_seconds{{window="{_esc(n)}"}} {_fmt(v[1])}' for n, v in w.items()]
            out += ["# HELP claude_quota_status 1 for the window's current status, 0 for the others (all 0: a status not seen before)", "# TYPE claude_quota_status gauge"]
            out += [f'claude_quota_status{{window="{_esc(n)}",state="{s}"}} {int(v[2] == s)}' for n, v in w.items() for s in STATES]
            out += ["# HELP claude_quota_collections_total Successful polls", "# TYPE claude_quota_collections_total counter",
                    f'claude_quota_collections_total{{source="probe"}} {self.collections}',
                    "# HELP claude_quota_collection_failures_total Failed polls by reason", "# TYPE claude_quota_collection_failures_total counter"]
            out += [f'claude_quota_collection_failures_total{{reason="{r}"}} {n}' for r, n in self.failures.items()]
            out += ["# HELP claude_quota_last_collection_timestamp_seconds Unix time of the last successful poll", "# TYPE claude_quota_last_collection_timestamp_seconds gauge"]
            if self.last is not None:
                out.append(f"claude_quota_last_collection_timestamp_seconds {_fmt(self.last)}")
        return "\n".join(out) + "\n"


class Poller:
    def __init__(self, runner, log, scanner, image, provider, policy, gateway="", interval_s=600.0, timeout_s=90.0,
                 wall=time.time, clock=time.monotonic, make_name=None, tracker=None):
        self.runner, self.log, self.scanner = runner, log, scanner
        self.image, self.provider, self.policy, self.gateway = image, provider, policy, gateway
        self.interval_s, self.timeout_s, self.wall, self.clock = interval_s, timeout_s, wall, clock
        self.make_name = make_name or (lambda: PREFIX + secrets.token_hex(6))
        self.metrics, self.sandbox, self.stop = QuotaMetrics(), None, threading.Event()
        self.tracker = tracker  # turns.Tracker (None: no per-turn cost and quota records)
        self.last_tick, self.seen_statuses = clock(), set()

    def _new(self) -> Sandbox:
        return Sandbox(self.runner, self.log, self.scanner, Deadline(FOREVER), self.make_name(), self.image, self.provider, self.policy, self.gateway)

    def reap(self) -> None:
        """Delete every `rq-` sandbox: this is the only poller (one replica, Recreate), so any other is a leftover of a crash or a restart."""
        sb = self._new()
        r = self.runner.run(["openshell", "sandbox", "list"], timeout=30, env=sb.env)
        if r.rc != 0 or r.timed_out:  # a failed listing disables the reaper: say so
            self.log.warning("quota sandbox list failed", rc=r.rc, timed_out=r.timed_out or None, tail=tail_lines(r.stderr or r.stdout, self.scanner, 3))
            return
        for name in own_sandboxes(r.stdout, PREFIX):
            d = self.runner.run(["openshell", "sandbox", "delete", name], timeout=60, env=sb.env)
            self.log.info("reaped quota sandbox", sandbox=name, rc=d.rc, timed_out=d.timed_out or None)

    def drop(self) -> None:
        if self.sandbox:
            try:
                self.sandbox.delete()
            except Exception as e:  # noqa: BLE001 - a failed delete must not end the loop; the next create's reap() retries
                self.log.warning("quota sandbox drop failed", detail=f"{type(e).__name__}: {e}")
            self.sandbox = None

    def _probe(self) -> str:
        if self.sandbox is None:
            self.reap()
            sb = self._new()
            try:
                sb.create()
            except StepError as e:
                sb.delete()  # create may have half-succeeded
                raise PollError("sandbox_create_failed", e.detail, e.tail)
            self.sandbox = sb
        r = self.sandbox.exec_result(PROBE, SBX_ENV, self.timeout_s)
        if r.timed_out:
            self.drop()
            raise PollError("exec_timeout", f"probe exceeded {self.timeout_s:.0f}s")
        if r.rc != 0:  # the script ends in `true`: a non-zero exit is the exec itself (the sandbox is gone or the gateway failed)
            self.drop()
            raise PollError("exec_failed", f"exec exited {r.rc}", tail_lines(r.stderr or r.stdout, self.scanner, 5))
        return r.stdout

    def tick(self) -> bool:
        out = ""
        try:
            out = self._probe()
            windows, shape = parse(out)
        except PollError as e:
            if e.reason == "no_event":  # parse() has no scanner: attach the probe output here
                e.tail = tail_lines(out, self.scanner, 5)
            self.metrics.failure(e.reason)
            self.log.warning("quota poll failed", reason=e.reason, detail=e.detail, tail=e.tail)
            self.last_tick = self.clock()
            return False
        except Exception as e:  # noqa: BLE001 - the loop must survive anything
            self.metrics.failure("other")
            self.log.warning("quota poll failed", reason="other", detail=f"{type(e).__name__}: {e}",
                             tail=tail_lines(chr(10).join(traceback.format_exc().splitlines()[-15:]), self.scanner))
            self.drop()
            self.last_tick = self.clock()
            return False
        for name, (_, _, status) in windows.items():
            key = str(status)  # the status is raw JSON: a list or dict is unhashable
            if key not in STATES and key not in self.seen_statuses:
                self.seen_statuses.add(key)
                self.log.warning("quota status not seen before", window=name, status=re.sub(r"[^A-Za-z0-9_ .-]", "?", key)[:40], **shape)
        self.metrics.success(windows, self.wall())
        if self.tracker:
            self.tracker.record_stream("probe", out, self.log)
        self.log.info("quota polled", windows={n: round(v[0], 4) for n, v in windows.items()})
        self.last_tick = self.clock()
        return True

    def healthy(self) -> bool:  # the loop is alive (a failed poll is not a dead loop: restarting the pod would not help)
        return self.clock() - self.last_tick <= 3 * self.interval_s + self.timeout_s + 700  # create can take 600 s

    def run_forever(self) -> int:
        while not self.stop.is_set():
            self.tick()
            self.stop.wait(self.interval_s)
        self.drop()
        return 0


def serve(poller: Poller, port: int):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            ok = path == "/healthz" and poller.healthy()
            code = 200 if ok or path == "/metrics" else (503 if path == "/healthz" else 404)
            body = (poller.metrics.render() + (poller.tracker.metrics.render("claude_turn_") if poller.tracker else "")).encode() if path == "/metrics" else b"ok\n" if ok else b"stale\n" if code == 503 else b"not found\n"
            self.send_response(code)
            if path == "/metrics":
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
