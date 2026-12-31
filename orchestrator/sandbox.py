"""The sandbox, only through the `openshell` CLI (ported from sandbox/run-by-hand.sh and pr-autoreview.py)."""
import base64
import binascii
import json
import os
import re
import time

from .deadline import Deadline
from .errors import StepError
from .proc import Result, clean_env, describe
from .scan import tail_lines

# The recipe's environment, as run-by-hand.sh sets it for the start exec.
SBX_ENV = ("HOME=/tmp/home", "CLAUDE_CONFIG_DIR=/tmp/home/.claude", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1",
           "DISABLE_TELEMETRY=1", "DISABLE_AUTOUPDATER=1")
# Optional local model backend (the jewzaam-reviews `local` level for selector and dedup, Claude fallback): passed to the recipe only when set.
# Its key never comes this way: provider OPENSHELL_LOCAL_PROVIDER holds it and the sandbox sees only a placeholder.
LOCAL_ENV = ("REVIEW_ORCHESTRATOR_BASE_URL_LOCAL", "REVIEW_ORCHESTRATOR_MODEL_LOCAL")


def recipe_env() -> tuple:
    return SBX_ENV + tuple(f"{k}={os.environ[k]}" for k in LOCAL_ENV if os.environ.get(k))


def provider_flags(provider: str) -> list:
    return [x for p in (provider, os.environ.get("OPENSHELL_LOCAL_PROVIDER")) if p for x in ("--provider", p)]
# $1 token, $2 owner/repo, $3 pr, $4 base ref, $5 prior-threads json path (empty: none). A per-attempt token so an old rc is never read as this attempt's.
START_SH = (
    "set -e; mkdir -p /tmp/home /sandbox/files /sandbox/run; cd /sandbox/run; rm -f rc rc.tmp pid recipe.log; "
    "printf '%s' \"$1\" > token; cd /sandbox/source; "
    "setsid bash -c 'recipe.sh \"$1\" \"$2\" \"$3\" \"$4\" > /sandbox/run/recipe.log 2>&1; "
    "echo $? > /sandbox/run/rc.tmp && mv /sandbox/run/rc.tmp /sandbox/run/rc' recipe \"$2\" \"$3\" \"$4\" \"$5\" "
    "< /dev/null > /dev/null 2>&1 & echo $! > /sandbox/run/pid"
)
# $1 token. Prints done <rc> | running | dead | absent.
STATUS_SH = (
    "cd /sandbox/run 2>/dev/null || { echo absent; exit 0; }; "
    "[ \"$(cat token 2>/dev/null)\" = \"$1\" ] || { echo absent; exit 0; }; "
    "if [ -f rc ]; then echo \"done $(cat rc)\"; exit 0; fi; "
    "p=$(cat pid 2>/dev/null); if [ -n \"$p\" ] && kill -0 \"$p\" 2>/dev/null; then echo running; else echo dead; fi"
)
# recipe.log says which step failed; the review step writes its own reason to /sandbox/files/*.err (login failure, plugin error), so its last lines come too
TAIL_SH = ("tail -n 6 /sandbox/run/recipe.log 2>/dev/null; for f in /sandbox/files/*.err; do [ -s \"$f\" ] && { echo \"== $(basename \"$f\")\"; tail -n 8 \"$f\"; }; done 2>/dev/null; true")
TAIL_LINES = 30  # budget of the failure tail: recipe.log (6) + two .err files (8 + a header line each) fit
MAX_STATUS_FAILURES = 10
USAGE_LIMITED_RC = "75"  # recipe.sh exit code for a usage limit (EX_TEMPFAIL)
USAGE_LIMITED = re.compile(r"usage_limited resetsAt=(\d+)")
HEARTBEAT_S = 300


def openshell_env(gateway: str = "") -> dict:
    # sandbox list/create are workspace-scoped (run-by-hand.sh exports the same default); an explicit OPENSHELL_WORKSPACE wins.
    extra = {"OPENSHELL_WORKSPACE": os.environ.get("OPENSHELL_WORKSPACE") or "openshell-sandboxes"}
    if gateway:
        extra["OPENSHELL_GATEWAY"] = gateway
    return clean_env(extra)


NAME_PREFIX = "ra-"  # one-shot / by-hand; the watch Deployment names (and reaps) `rw-` (Config.sandbox_prefix)
WATCH_PREFIX = "rw-"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Creator marker: set on every sandbox this orchestrator creates (`sandbox create --label`, openshell v0.1.13 main.rs:1699), so the reaper lists only
# `sandbox list --selector` (main.rs:1783) matches. A name prefix alone proves nothing about who made a sandbox.
MARKER = "created-by=automated-review"
EXISTS = re.compile(r"already ?exists", re.I)


def own_sandboxes(listing: str, prefix: str = NAME_PREFIX) -> list:
    """Sandbox names `<prefix><12 hex>` (exactly what sandbox_name() makes) in `openshell sandbox list` output; any other prefix never matches.
    The column layout is NOT verified (no openshell offline), so this does not parse columns: it finds whole words (ANSI colour stripped),
    in any table or one-per-line format."""
    own = re.compile(r"(?<![\w-])" + re.escape(prefix) + r"[0-9a-f]{12}(?![\w-])")
    return sorted(set(own.findall(ANSI.sub("", listing or ""))))


class Sandbox:
    def __init__(self, runner, log, scanner, deadline: Deadline, name: str, image: str, provider: str, policy: str,
                 gateway: str = "", sleep=time.sleep, poll_s: float = 30.0, cancel=None):
        self.cancel = cancel  # a CancelToken: checked at every poll of wait()
        self.runner, self.log, self.scanner, self.deadline = runner, log, scanner, deadline
        self.name, self.image, self.provider, self.policy = name, image, provider, policy
        self.sleep, self.poll_s = sleep, poll_s
        self.env = openshell_env(gateway)
        self.created = False
        self.on_exists = None  # (attempt start, unix time) -> True when it removed the orphan CR behind a 409 AlreadyExists; create is then retried once

    def _run(self, step, reason, argv, timeout, what, capped=True):
        r = self.runner.run(["openshell", *argv], timeout=self.deadline.cap(timeout) if capped else timeout, env=self.env)
        if capped and r.timed_out and self.deadline.expired():
            raise StepError("deadline", "deadline_exceeded", f"{what} cut off by the overall deadline")
        if r.timed_out or r.rc != 0:
            raise StepError(step, reason, f"{what} " + ("timed out" if r.timed_out else f"failed (exit {r.rc})"),
                            tail_lines(r.stderr or r.stdout, self.scanner))
        return r.stdout

    def _exec(self, step, reason, script, args=(), env=(), timeout=100, what="exec", capped=True):
        flags = [x for e in env for x in ("--env", e)]
        return self._run(step, reason, ["sandbox", "exec", "-n", self.name, "--no-tty", "--timeout", str(int(max(timeout - 10, 5))),
                                        *flags, "--", "sh", "-c", script, "sh", *args], timeout, what, capped)

    def exec_result(self, script, env, timeout) -> Result:
        """Run `sh -c script` and return the raw result, whatever its exit code (the quota poller reads output of a failing probe)."""
        flags = [x for e in env for x in ("--env", e)]
        return self.runner.run(["openshell", "sandbox", "exec", "-n", self.name, "--no-tty", "--timeout", str(int(max(timeout - 10, 5))),
                                *flags, "--", "sh", "-c", script], timeout=timeout, env=self.env)

    def check_gateway(self) -> None:
        self._run("create", "gateway_unreachable", ["sandbox", "list"], 30, "gateway check")

    def create(self) -> None:
        left = self.runner.run(["openshell", "sandbox", "delete", self.name], timeout=self.deadline.cap(60), env=self.env)  # a leftover of an earlier attempt
        self.log.info("leftover sandbox cleanup", sandbox=self.name, rc=left.rc, timed_out=left.timed_out or None)  # rc != 0 is the normal "none there"
        t0, started = time.monotonic(), time.time()
        self.created = True  # delete even if create half-succeeded
        argv = ["sandbox", "create", "--name", self.name, "--label", MARKER, "--from", self.image, *provider_flags(self.provider), "--policy", self.policy,
                "--detach", "--", "sleep", str(int(self.deadline.remaining()) + 300)]
        try:
            self._run("create", "sandbox_create_failed", argv, 600, "sandbox create")
        except StepError as e:
            if not (self.on_exists and any(EXISTS.search(x) for x in e.tail) and self.on_exists(started)):
                raise
            self._run("create", "sandbox_create_failed", argv, 600, "sandbox create")
        self.log.info("sandbox created", sandbox=self.name, seconds=round(time.monotonic() - t0, 1))

    def listed(self) -> set:
        """Names of this prefix the gateway lists now; raises when it cannot list (never an empty answer from a failed call)."""
        return set(own_sandboxes(self._run("create", "gateway_unreachable", ["sandbox", "list"], 30, "sandbox list"), self.name[:3]))

    def adoptable(self, token: str) -> bool:
        """True (and the sandbox is now this run's, so it gets deleted at the end) when a sandbox of this name is listed and its recipe, started with this
        token by an earlier process, is still running or ended with rc 0. Anything else (not listed, no exec, absent, dead, failed) is False:
        create() then deletes the leftover and the review starts fresh."""
        try:
            if self.name not in self.listed() or self.status(token) not in ("running", "done 0"):
                return False
        except StepError:
            return False
        self.created = True
        return True

    def upload(self, repo_dir) -> None:
        # destination is the PARENT: the uploaded directory's name is the target name (gotcha 11); --no-git-ignore keeps pr-context.md.
        self._run("upload", "upload_failed", ["sandbox", "upload", self.name, "--no-git-ignore", str(repo_dir), "/sandbox/source"], 600, "upload")

    def upload_context(self, context_dir) -> None:
        """<context_dir> (named `context`, holding <owner>/<repo> trees) lands at /sandbox/context: beside the checkout, so the PR's diff never sees it."""
        self._run("upload", "upload_failed", ["sandbox", "upload", self.name, "--no-git-ignore", str(context_dir), "/sandbox"], 600, "context upload")

    def upload_prior(self, prior_dir) -> str:
        """Upload <prior_dir> (holding prior.json) beside the checkout; returns the path of prior.json inside the sandbox."""
        self._run("upload", "upload_failed", ["sandbox", "upload", self.name, "--no-git-ignore", str(prior_dir), "/sandbox/source"], 300, "prior upload")
        return f"/sandbox/source/{os.path.basename(str(prior_dir))}/prior.json"

    def start_recipe(self, token: str, slug: str, pr: int, base_ref: str, prior: str = "") -> None:
        self._exec("run", "recipe_process_dead", START_SH, (token, slug, str(pr), f"origin/{base_ref}", prior), recipe_env(), 120, "recipe start")

    def status(self, token: str) -> str:
        out = self._exec("run", "gateway_unreachable", STATUS_SH, (token,), (), 60, "recipe status")
        lines = out.strip().splitlines()
        return lines[-1].strip() if lines else ""

    def log_tail(self) -> list:
        try:  # its own short bound, not the deadline's: it runs exactly when the deadline has expired
            return tail_lines(self._exec("run", "other", TAIL_SH, (), (), 30, "log tail", capped=False), self.scanner, n=TAIL_LINES)
        except StepError as e:
            self.log.warning("recipe log tail unavailable", reason=e.reason, detail=e.detail)
            return []

    def wait(self, token: str) -> None:
        """Poll until the recipe ends. A failed status call is retried (one dropped exec must not abandon a running review)."""
        failures = 0
        t0 = last_beat = self.deadline.clock()
        while True:
            if self.cancel:
                self.cancel.check()
            try:
                st = self.status(token)
                failures = 0
            except StepError as e:
                if e.step == "deadline":  # the status call itself ran into the deadline: still fetch the tail
                    raise StepError("deadline", "deadline_exceeded", "recipe still running at the deadline", self.log_tail()) from e
                failures += 1
                self.log.warning("status check failed", reason=e.reason, detail=e.detail, consecutive=failures)
                if failures >= MAX_STATUS_FAILURES:
                    raise StepError("run", "gateway_unreachable", f"{failures} status checks in a row failed", e.tail)
                st = ""
            if st.startswith("done "):
                rc = st.split()[1]
                if rc == USAGE_LIMITED_RC:  # recipe.sh die(): claude reported its usage limit; the last log line carries the reset time
                    tail = self.log_tail()
                    hit = next((m for m in map(USAGE_LIMITED.search, reversed(tail)) if m), None)
                    e = StepError("run", "usage_limited", "the Claude usage limit is reached", tail)
                    e.resets_at = float(hit.group(1)) if hit else 0.0
                    raise e
                if rc != "0":
                    raise StepError("run", "recipe_nonzero_exit", f"recipe exited {rc[:4]}", self.log_tail())
                return
            if st in ("dead", "absent"):
                raise StepError("run", "recipe_process_dead", f"recipe is {st}: no exit code (killed, or the sandbox restarted)", self.log_tail())
            if self.deadline.expired():
                raise StepError("deadline", "deadline_exceeded", "recipe still running at the deadline", self.log_tail())
            now = self.deadline.clock()
            if now - last_beat >= HEARTBEAT_S:  # a long review is otherwise silent between "recipe started" and its end
                last_beat = now
                self.log.info("recipe running", step="run", elapsed_s=round(now - t0), status=st or "unknown")
            self.sleep(min(self.poll_s, max(self.deadline.remaining(), 0.0)))

    def read_stats(self, cap: int):
        out = self._exec("collect", "outputs_missing", "head -c 65536 /sandbox/files/out-stats.json", (), (), 60, "out-stats read")
        try:
            stats = json.loads(out)
            files, size = int(stats["files"]), int(stats["bytes"])
            if files < 0 or size < 0:
                raise ValueError("negative")
        except (ValueError, KeyError, TypeError, OverflowError):  # int(Infinity) is an OverflowError
            raise StepError("collect", "outputs_missing", "no usable out-stats.json from the sandbox")
        self.log.info("sandbox output", files=files, bytes=size, cap_bytes=cap)
        if size > cap:
            raise StepError("collect", "outputs_over_cap", f"the sandbox produced {size} bytes, cap is {cap}")
        return files, size

    def fetch_turns(self, cap: int = 4 * 1024 * 1024) -> bytes:
        """Best effort, for a review that did not reach collect: just turns.jsonl and costs.json as a tar. b"" when nothing could be read.
        Not capped by the review deadline (like log_tail): a review that ran out of time spent the most."""
        script = f"cd /sandbox/files && find turns.jsonl costs.json -maxdepth 0 2>/dev/null | tar cf - -T - 2>/dev/null | head -c {cap + 1} | base64 -w0"
        try:
            raw = base64.b64decode(self._exec("collect", "outputs_missing", script, (), (), 60, "turns fetch", capped=False).strip().encode(), validate=True)
        except Exception as e:  # noqa: BLE001 - never changes the review's outcome
            self.log.warning("turn data not fetched", step="collect", detail=type(e).__name__ + (f": {e.reason}" if isinstance(e, StepError) else ""))
            return b""
        return raw if len(raw) <= cap else b""

    def fetch_tar(self, cap: int) -> bytes:
        script = f"cd /sandbox/files && tar -cf - . | head -c {cap + 1} | base64 -w0"
        out = self._exec("collect", "outputs_missing", script, (), (), 300, "output fetch")
        try:
            raw = base64.b64decode(out.strip().encode(), validate=True) if out.strip() else b""
        except (binascii.Error, ValueError):
            raise StepError("collect", "outputs_invalid", "output stream is not base64")
        if len(raw) > cap:
            raise StepError("collect", "outputs_over_cap", f"archive exceeds the {cap}-byte cap")
        if not raw:
            raise StepError("collect", "outputs_missing", "empty output archive")
        return raw

    def delete(self) -> bool:
        if not self.created:
            return True
        r = self.runner.run(["openshell", "sandbox", "delete", self.name], timeout=60, env=self.env)
        ok = r.rc == 0 and not r.timed_out
        if not ok:
            self.log.warning("sandbox delete failed", sandbox=self.name, cmd=describe(["openshell", "sandbox", "delete"]), tail=tail_lines(r.stderr, self.scanner, 3))
        return ok
