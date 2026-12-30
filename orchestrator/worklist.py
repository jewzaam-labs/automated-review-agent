"""Worklist mode: every tick re-read a file of PR URLs (a mounted ConfigMap) and review each listed PR whose head has no automated review yet.

Not ported from the laptop flow (see docs/phase2-orchestrator-oneshot.md): candidate search in file mode (the owner lists the PRs; discover.py
adds it, and then orders stacks), stack order in file mode (list order is review order), the opt-in label and workflow gate, the on-disk backoff (an in-memory failed-head memory replaces it).
State labels (automated-review/<state>, one per PR) are set here (see _label), with commit statuses `automated-review/running` (hub) and
`automated-review/error` (binds the error state to a head, see _consider), /metrics, a gateway check each tick and the sandbox reaper (_reap)."""
import json
import math
import re
import threading
import time
import traceback
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .cancel import CancelToken
from .deadline import Deadline
from .errors import StepError
from .github import AGENT_DONE, PR_URL, SKIP_LABEL, STATE_PREFIX, STATES, account_matches, agent_labels, bare_login, parse_pr_url, permit_state, reviewable
from .metrics import Metrics
from .turns import Tracker
from .run import run_review, sandbox_name
from .sandbox import MARKER, openshell_env, own_sandboxes
from .scan import tail_lines
from .threads import Threads

DEFAULT_OWNERS = ("jewzaam", "jewzaam-labs", "thelenorith")
# The retry policy, in one place. INFRA_REASONS are the platform's fault (usage_limited also holds every new attempt until the reported reset): retried forever with exponential backoff, never remembered.
# clone_failed mixes a flaky git fetch with deterministic causes: CLONE_TRIES per head (with the same backoff), then remembered.
# A maintainer's `/autoreview` review permits the head it was submitted at, and a maintainer's comment `/autoreview <sha>` the head that sha starts (github.permit_state), including that head's retries above; nothing is consumed, a new head needs a new review or comment.
# Every other reason is deterministic or expensive: remembered per head in `failed`.
INFRA_REASONS = ("sandbox_create_failed", "upload_failed", "gateway_unreachable", "github_api_error", "usage_limited")
CLONE_TRIES = 3
BACKOFF_BASE_S, BACKOFF_MAX_S = 60.0, 1800.0
USAGE_QUERY = 'max(claude_quota_status{state="rejected"})'
USAGE_CHECK_S, USAGE_TIMEOUT_S, USAGE_MAX_BYTES = 60.0, 5.0, 1 << 20


def retry_delay(failures: int) -> float:
    """Seconds to wait after the n-th consecutive failure at one head: 1 min, 2, 4, ... capped at 30 min."""
    return min(BACKOFF_BASE_S * 2 ** min(failures - 1, 16), BACKOFF_MAX_S)  # the exponent is bounded: 2 ** 1100 overflows the float conversion


DISMISS_LABEL = "review-dismissed"
ERROR_CONTEXT, RUNNING_CONTEXT = STATE_PREFIX + "error", STATE_PREFIX + "running"  # commit statuses; the hub reads RUNNING_CONTEXT (prs.ts)
READ_WORKERS = 8  # threads that read the listed PRs' state at the start of a tick (decisions and writes stay in list order on the tick thread)
REVIEW_RECHECK = 10  # ticks a posted review at a head is trusted without reading the review pages again
FULL_PASS_S = 1800  # a PR the search lists unchanged is still read at least this often (a change GitHub did not reflect in `updated_at`)
REAP_EVERY = 10  # ticks between reaper runs (the first tick is one)
STATUS_RETRY_S = 1800  # a repo whose status write got a permission 403 is tried again after this long
COMMENT = re.compile(r"(?:^|\s)#")


def parse_worklist(text: str, owners=DEFAULT_OWNERS):
    """(urls in file order without duplicates, [(line number, reason)]). One URL per line; `#` starts a comment (whole line or after the URL)."""
    allowed = {o.lower() for o in owners}
    urls, skipped, seen = [], [], set()
    for no, raw in enumerate((text or "").splitlines(), 1):
        line = COMMENT.split(raw.lstrip("﻿"), 1)[0].strip()
        if not line:
            continue
        if not PR_URL.match(line):
            skipped.append((no, "not a pull request url"))
            continue
        owner, repo, n = parse_pr_url(line)
        if owner.lower() not in allowed:
            skipped.append((no, "owner not allowed"))
        elif line.lower() not in seen:
            seen.add(line.lower())
            urls.append(line)
    return urls, skipped


class Watcher:
    def __init__(self, cfg, deps, log, path, owners=DEFAULT_OWNERS, poll_s=60.0, max_parallel=2, grace_s=25.0,
                 review=run_review, clock=time.monotonic, spawn=None, wall=time.time, reap_every=REAP_EVERY, discovery=None):
        self.cfg, self.deps, self.log, self.path = cfg, deps, log, path
        self.discovery = discovery  # discover.Discovery or None; path may be empty (search mode: no file) or both are set (`both`)
        self.owners, self.poll_s, self.max_parallel, self.grace_s = tuple(owners), poll_s, max(1, max_parallel), grace_s
        self.review, self.clock, self.wall, self.reap_every = review, clock, wall, max(1, reap_every)
        if getattr(deps, "metrics", None) is None:
            deps.metrics = Metrics()
        if getattr(deps, "turns", None) is None:
            deps.turns = Tracker(deps.metrics)
        if not hasattr(deps, "live"):
            deps.live = set()
        if not hasattr(deps, "running"):
            deps.running = set()
        if not hasattr(deps, "cancels"):
            deps.cancels = {}
        self.cancels = deps.cancels  # key -> CancelToken of the review in flight; guarded by lock
        self.metrics = deps.metrics
        self.metrics.set_owners(self.owners)
        if getattr(cfg, "token_expires_at", None) is not None:  # the configured fallback; a header on a later GET overrides it
            self.metrics.set("autoreview_github_token_expiry_timestamp_seconds", cfg.token_expires_at)
        if getattr(cfg, "tokens", None) is not None:  # GitHub App: the gauge is the real expires_at of the soonest-expiring installation token
            cfg.tokens.on_mint = lambda exp: exp is not None and self.metrics.set("autoreview_github_token_expiry_timestamp_seconds", exp)
            cfg.tokens.on_info = lambda msg, **f: self.log.info(msg, step="token_mint", **f)
            exp = cfg.tokens.earliest_expiry()
            if exp is not None:
                self.metrics.set("autoreview_github_token_expiry_timestamp_seconds", exp)
        self.prs_seen = set()  # (state, repo) pairs written to autoreview_prs on the previous tick
        self.found_seen = set()  # repos written to autoreview_discovered_prs on the previous tick
        deps.github.on_warn = lambda text: self.log.warning("label colour not set (needs Issues or Pull requests write)", step="label_set", detail=text)
        deps.github.on_headers = self.metrics.github_headers  # rate limit and token expiry from every response
        deps.github.beat = self._beat  # every finished GitHub request on the tick thread is progress (a PR with many pages is slow, not stuck)
        self.spawn = spawn or self._thread
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.inflight = {}   # key -> thread; guarded by lock
        self.failed = {}     # key -> head sha of a review that failed with a step error (not retried until the head changes)
        self.reviewed = {}   # key -> head sha this process already reviewed (a dry run posts nothing, so GitHub cannot say)
        self.clone_tries = {}  # key -> (head sha, clone_failed count at that head)
        self.labels = {}     # key -> the PR's labels as last read or written (so a label change needs no extra GET)
        self.errored = set()  # keys whose `error` label this process set (if setting it failed, `failed` alone keeps the head skipped)
        self.backoff = {}    # key -> (head sha, consecutive retryable failures at that head, clock time of the next attempt)
        self.usage_hold = 0.0  # clock time before which no review starts (the reported reset of a Claude usage limit)
        self.usage_checked = -USAGE_CHECK_S  # clock time of the last Prometheus query for an early lift
        self.seen = {}       # key -> (head sha or "", clock time it was first due / waiting): the queue wait
        self.side = {}       # (kind, key) -> (head sha + labels it failed at, consecutive failures, clock time of the next attempt): per-tick side effects
        self.heads = {}      # key -> head sha of the review in flight (for the statuses)
        self.ticks = 0
        self.adopt = set()   # sandbox names of the open PR heads this tick will review or already reviews: the reaper keeps them (a restart adopts the running ones)
        self.read_failed = False  # a PR could not be read this tick: its head is unknown, so the reaper waits for the next due tick
        self.reap_due = None  # (runner, env) set by _gateway on a reaper tick; the reap itself runs at the end of the tick, when `adopt` is complete
        self.names = {}      # key -> sandbox name of the review in flight
        self.gateway_ok = True
        self.status_denied = {}  # "owner/repo" -> clock time of a permission 403 on a status write: that repo's error state is label-only for STATUS_RETRY_S
        self._tick_thread = None
        self._pre = {}  # url -> future of its prefetch, for this tick
        self._readers = set()  # thread idents of this tick's read workers: their finished requests are progress too
        self.at_head = {}    # key -> (head sha, tick number): this account's review at that head was seen on GitHub (re-read every REVIEW_RECHECK ticks)
        self.decided = {}    # key -> (search `updated_at`, clock time) of a stable decision: unchanged and under FULL_PASS_S old, the PR is not read
        self._gated = set()  # url.lower() of this tick's discovered PRs that are not explicit watch URLs: only these need the author-or-permit-review rule
        self._upd = {}       # url.lower() -> `updated_at` of this tick's search (discovered PRs only; a PR only in the file has none)
        self.finished = {}   # key -> number of reviews of it that ended in this process (a prefetch older than that is stale)
        self.last_tick = clock()  # liveness: the process counts as alive for a full window after start

    @staticmethod
    def _thread(fn):
        t = threading.Thread(target=fn, daemon=True)  # daemon: a stop must not wait for a review (it runs detached in its sandbox)
        t.start()
        return t

    def _beat(self) -> None:
        if threading.get_ident() in (self._tick_thread, *self._readers):  # review threads call GitHub too; they must not mask a stuck tick
            self.last_tick = self.clock()

    def healthy(self) -> bool:
        return self.clock() - self.last_tick <= 3 * self.poll_s

    def _crash(self, e) -> dict:
        """Fields for an unexpected exception: type and message, plus a scanned, capped traceback tail (as run_review logs it)."""
        return {"detail": f"{type(e).__name__}: {e}", "tail": tail_lines("\n".join(traceback.format_exc().splitlines()[-15:]), self.log.scanner)}

    def _read(self):
        try:
            with open(self.path, encoding="utf-8-sig") as fh:
                return fh.read()
        except (OSError, ValueError) as e:  # unreadable, missing or not text: keep running, try again next tick
            self.log.error("worklist unreadable", path=str(self.path), detail=f"{type(e).__name__}: {e}")
            return None

    def _maybe_lift_usage_hold(self) -> None:
        """While held and ORCH_PROMETHEUS_URL is set, ask Prometheus (at most once per USAGE_CHECK_S) whether the limit is gone; lift only on exactly one sample of 0. Never raises."""
        url = getattr(self.cfg, "prometheus_url", "")
        now = self.clock()
        if not url or self.usage_hold <= now or now - self.usage_checked < USAGE_CHECK_S:
            return
        self.usage_checked = now
        try:
            q = url.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode({"query": USAGE_QUERY})
            with urllib.request.urlopen(q, timeout=USAGE_TIMEOUT_S) as r:  # http(s) only: checked in cli.py
                body = json.loads(r.read(USAGE_MAX_BYTES))
            res = body["data"]["result"]  # untrusted: any other shape lands in the except
            if body["status"] == "success" and isinstance(res, list) and len(res) == 1:
                v = float(res[0]["value"][1])
                if math.isfinite(v) and v == 0:
                    self.usage_hold = 0.0
                    self.log.info("usage limit lifted early")
        except Exception as e:  # network, JSON or shape: keep the hold
            self.log.warning("usage limit check failed", detail=type(e).__name__)

    def tick(self) -> None:
        self._tick_thread = threading.get_ident()
        self.last_tick = self.clock()  # liveness is progress through the list, not the length of a whole tick
        self._maybe_lift_usage_hold()
        self.adopt, self.read_failed = set(), False
        text = self._read() if self.path else ""  # search mode has no file
        found, derr = self._discover()
        # The poll gauge is the worklist read and listed (and the search, when configured); a PR that cannot be read is counted in
        # autoreview_pr_read_failures_total instead. A failed search keeps the previous list for this tick but does not advance the gauge.
        self._gateway()
        if text is not None:
            urls, skipped = parse_worklist(text, self.owners)
            have = {u.lower() for u in found}
            urls = found + [u for u in urls if u.lower() not in have]  # discovered first (stack order), then the explicit includes
            # repos of the previous tick stay known one more tick, so their gauge series can be zeroed rather than land in `other`
            self.metrics.set_repos({f"{o}/{r}" for o, r, _ in map(parse_pr_url, urls)} | {repo for _, repo in self.prs_seen} | self.found_seen)
            if self.discovery:
                self._count_found(found)
            for no, why in skipped:
                self.log.warning("skipped", line=no, reason=why)
            self._upd = dict(getattr(self.discovery, "updated", {})) if self.discovery else {}
            explicit = {u.lower() for u in parse_worklist(text, self.owners)[0]}
            self._gated = {u.lower() for u in found} - explicit  # an explicitly listed URL is the owner's own request: never gated
            same = {u for u in urls if self._unchanged(u)}
            self.log.info("listed", count=len(urls), unchanged=len(same))
            if same:
                self.metrics.inc("autoreview_pr_reads_skipped_total", len(same))
            pool = ThreadPoolExecutor(max(1, min(READ_WORKERS, len(urls))), initializer=lambda: self._readers.add(threading.get_ident()))
            self._pre = {url: pool.submit(self._prefetch, url) for url in urls if url not in same}  # the reads overlap; the decisions below stay in list order
            for url in urls:
                if self.stop.is_set():
                    break
                if url in same:
                    continue
                self.last_tick = self.clock()
                try:
                    self._consider(url)
                except StepError as e:  # reading the PR or its reviews failed: retried next tick
                    self.metrics.inc("autoreview_pr_read_failures_total", step=e.step, reason=e.reason)
                    self.read_failed = True
                    self.log.warning("skipped", url=url, reason="cannot read the pull request", why=e.reason, detail=e.detail)
                except Exception as e:  # noqa: BLE001 - one bad entry must not stop the loop
                    self.read_failed = True
                    self.metrics.inc("autoreview_pr_read_failures_total", step="clone", reason="other")
                    self.log.error("skipped", url=url, reason="unexpected error", **self._crash(e))
            pool.shutdown(wait=not self.stop.is_set(), cancel_futures=True)
            self._readers.clear()
            self._pre = {}
            self._count_prs(urls)  # also with an empty list: every earlier series drops to 0
            if self.reap_due and not self.read_failed and not self.stop.is_set():
                self._reap(*self.reap_due)
        self.reap_due = None
        if text is not None and derr is None and not self.stop.is_set():
            self.metrics.set("autoreview_last_poll_success_timestamp_seconds", self.wall())
        self.last_tick = self.clock()

    def _unchanged(self, url: str) -> bool:
        """The PR was decided stably at the `updated_at` the search lists now, less than FULL_PASS_S ago, and no review of it is in flight."""
        o, r, n = parse_pr_url(url)
        key = f"{o}/{r}#{n}".lower()
        d, t = self.decided.get(key), self._upd.get(url.lower())
        with self.lock:
            return bool(t and d and d[0] == t and self.clock() - d[1] < FULL_PASS_S and key not in self.inflight)

    def _discover(self):
        """(urls, error) from the search; a refresh that failed is counted and logged once (the previous list is returned with it)."""
        if not self.discovery:
            return [], None
        found, err, fresh = self.discovery.urls()
        if err and fresh:
            self.metrics.inc("autoreview_pr_read_failures_total", step=err.step, reason=err.reason)
            self.log.warning("search failed, previous list kept", step=err.step, reason=err.reason, detail=err.detail, kept=len(found))
        if fresh and not err:  # a degraded stack order (logged by Discovery) is counted too, once per refresh and repo
            for _, e in self.discovery.fallbacks:
                self.metrics.inc("autoreview_pr_read_failures_total", step=e.step, reason=e.reason)
        return found, err

    def _count_found(self, found) -> None:
        """autoreview_discovered_prs: the PRs the search listed, by repo; a repo that dropped out is written as 0 once."""
        counts = {}
        for u in found:
            o, r, _ = parse_pr_url(u)
            counts[f"{o}/{r}".lower()] = counts.get(f"{o}/{r}".lower(), 0) + 1
        for repo in counts.keys() | self.found_seen:
            self.metrics.set("autoreview_discovered_prs", counts.get(repo, 0), repo=repo)
        self.found_seen = set(counts)

    @staticmethod
    def _split(key: str):
        owner, rest = key.split("/", 1)
        repo, n = rest.rsplit("#", 1)
        return owner, repo, int(n)

    def _count_prs(self, urls) -> None:
        """autoreview_prs: the listed PRs by their state label as last read or written (a PR without one is not counted; `reviewing` only while its review is in flight)."""
        counts = {}
        for url in urls:
            o, r, n = parse_pr_url(url)
            key = f"{o}/{r}#{n}".lower()
            st = [x[len(STATE_PREFIX):] for x in self.labels.get(key, ()) if x.startswith(STATE_PREFIX) and x[len(STATE_PREFIX):] in STATES]
            if st[:1] == ["reviewing"] and key not in self.inflight:  # a cancelled or abandoned review keeps its label: not work in progress
                st = []
            for state in STATES:
                counts.setdefault((state, f"{o}/{r}".lower()), 0)
            if st:
                counts[(st[0], f"{o}/{r}".lower())] += 1
        for (state, repo), n in counts.items():
            self.metrics.set("autoreview_prs", n, state=state, repo=repo)
        for state, repo in self.prs_seen - counts.keys():  # a repo that left the worklist must not keep its last count
            self.metrics.set("autoreview_prs", 0, state=state, repo=repo)
        self.prs_seen = set(counts)

    def _gateway(self) -> None:
        """Once per tick: can the gateway list sandboxes? Not reachable: no new review starts this tick (gateway_unreachable, gateway_up 0).
        The same listing feeds the reaper (at the first tick and every `reap_every` ticks)."""
        runner = getattr(self.deps, "runner", None)
        due = self.ticks % self.reap_every == 0
        self.ticks += 1
        if runner is None:
            return
        env = openshell_env(self.cfg.gateway)
        try:
            r = runner.run(["openshell", "sandbox", "list"], timeout=30, env=env)
        except Exception as e:  # noqa: BLE001 - a spawn failure (OSError) must only pause new reviews, never end the loop
            self.gateway_ok = False
            self.metrics.set("autoreview_gateway_up", 0)
            self.log.warning("gateway unreachable", step="create", reason="gateway_unreachable", **self._crash(e))
            return
        self.gateway_ok = r.rc == 0 and not r.timed_out
        self.metrics.set("autoreview_gateway_up", int(self.gateway_ok))
        self.last_tick = self.clock()
        if not self.gateway_ok:
            self.log.warning("gateway unreachable", step="create", reason="gateway_unreachable", rc=r.rc, timed_out=r.timed_out or None,
                             tail=tail_lines(r.stderr or r.stdout, self.log.scanner))
        elif due and not self.cfg.keep_sandbox:
            self.reap_due = (runner, env)

    def _keep(self, owner, repo, n, head) -> None:
        self.adopt.add(sandbox_name(f"{owner}/{repo}", n, head, self.cfg.sandbox_prefix))

    def _reap(self, runner, env) -> None:
        """Delete this Deployment's sandboxes that this orchestrator created (the creator marker, via `sandbox list --selector`) and does not
        use: left by a crash, a SIGTERM abandon or a closed PR. Unmarked sandboxes (made by hand, by anyone else, or before the marker) are never
        touched; the prefix check stays as a second guard. `live` is read after the listing, so a sandbox created since is protected (run_review
        registers the name before it creates, and releases it only after its delete, i.e. after collect)."""
        try:
            r = runner.run(["openshell", "sandbox", "list", "--selector", MARKER], timeout=30, env=env)
        except Exception as e:  # noqa: BLE001
            self.log.warning("reap listing failed", **self._crash(e))
            return
        if r.rc != 0 or r.timed_out:
            self.log.warning("reap listing failed", rc=r.rc, timed_out=r.timed_out or None, tail=tail_lines(r.stderr or r.stdout, self.log.scanner, 3))
            return
        live = set(self.deps.live) | self.adopt
        for name in own_sandboxes(r.stdout, self.cfg.sandbox_prefix):
            if name in live or self.stop.is_set():
                continue
            try:
                r = runner.run(["openshell", "sandbox", "delete", name], timeout=60, env=env)
            except Exception as e:  # noqa: BLE001 - the reaper is best effort
                self.log.warning("reap failed", sandbox=name, **self._crash(e))
                self.metrics.inc("autoreview_orphan_reaps_total", kind="gateway", result="failed")
                continue
            self.last_tick = self.clock()
            if r.rc == 0:
                self.log.info("reaped sandbox", sandbox=name, rc=r.rc, timed_out=r.timed_out or None)
                self.metrics.inc("autoreview_orphan_reaps_total", kind="gateway", result="deleted")
            else:
                self.log.warning("reap failed", sandbox=name, rc=r.rc, timed_out=r.timed_out or None, tail=tail_lines(r.stderr or r.stdout, self.log.scanner, 3))
                self.metrics.inc("autoreview_orphan_reaps_total", kind="gateway", result="failed")

    def _status(self, key: str, sha: str, context: str, state: str, desc: str) -> None:
        """A commit status on the head (needs statuses: write). Never raises, never changes a review's outcome.
        A permission 403 turns statuses off for that repo only, for STATUS_RETRY_S; a rate-limit 403 is an ordinary failure."""
        if not self.cfg.post or not sha:
            return
        try:
            owner, repo, _ = self._split(key)
            if self._denied(owner, repo):
                return
            fail = self.deps.github.set_status(owner, repo, sha, context, state, desc)
        except Exception as e:  # noqa: BLE001
            fail = f"{type(e).__name__}: {e}"
        if fail:
            if "answered 403" in fail and "rate limit" not in fail.lower():  # only the message is visible here, not the headers
                self.status_denied[f"{owner}/{repo}".lower()] = self.clock()
                self.log.warning("commit statuses not writable, the error state stays label-only (needs statuses: write)", step="label_set", detail=fail)
            else:
                self.log.warning("status not set", step="label_set", pr=key, context=context, detail=fail)

    def _denied(self, owner: str, repo: str) -> bool:
        """Statuses are denied for this repo (a permission 403 within the last STATUS_RETRY_S); after that they are tried again."""
        repo_key = f"{owner}/{repo}".lower()
        t = self.status_denied.get(repo_key)
        if t is not None and self.clock() - t >= STATUS_RETRY_S:
            del self.status_denied[repo_key]
            return False
        return t is not None

    def _backing_off(self, kind: str, key: str, ident) -> bool:
        """A side effect (heal, error-label repair, error status read) that failed at this (head, labels) waits `retry_delay` before the next try."""
        e = self.side.get((kind, key))
        return bool(e and e[0] == ident and e[2] > self.clock())

    def _side(self, kind: str, key: str, ident, ok: bool) -> None:
        """Record the outcome: success clears; a failure doubles the wait. A new head or changed labels (the ident) restart the count."""
        e = self.side.get((kind, key))
        if ok:
            self.side.pop((kind, key), None)
            return
        n = (e[1] if e and e[0] == ident else 0) + 1
        self.side[(kind, key)] = (ident, n, self.clock() + retry_delay(n))

    def _label(self, key: str, state: str) -> bool:
        """Make `state` the only state label of the PR. Never raises and never changes a review's outcome: a failure is a warning.
        Dry runs (cfg.post false) touch no labels. Stale `reviewing` needs no lease: one orchestrator, so a PR labelled reviewing
        with no in-flight review of its key in this process is simply reviewed again (and relabelled)."""
        if not self.cfg.post:
            return True
        have = tuple(self.labels.get(key, ()))
        before = [x[len(STATE_PREFIX):] for x in have if x.startswith(STATE_PREFIX) and x[len(STATE_PREFIX):] in STATES]
        if before == [state]:
            return True
        try:
            owner, repo, n = self._split(key)
            now, fail = self.deps.github.set_state(owner, repo, n, state, have)
        except Exception as e:  # noqa: BLE001
            now, fail = have, f"{type(e).__name__}: {e}"
        self.labels[key] = tuple(now)
        if fail:
            self.log.warning("label not set", step="label_set", pr=key, state=state, detail=fail)
        if STATE_PREFIX + state in now:
            self.log.info("label state", pr=key, **{"from": ",".join(before) or "none", "to": state})
            (self.errored.add if state == "error" else self.errored.discard)(key)
        return not fail

    def _heal(self, key: str, meta) -> None:
        """A review exists at this head (on GitHub or made by this process) but the PR has no ready/findings label: a final label write failed,
        the review predates the labels, or `reviewing`/`pending` was left behind. Set `findings` when this account still has open finding threads,
        else `ready`. Never for an in-flight PR; a failed thread read leaves the label alone. Not called for closed/draft/dismissed PRs: their
        label is intentionally untouched. Dry runs touch nothing. A failed fetch or label write backs off (retry_delay) per head and labels."""
        if not self.cfg.post or any(STATE_PREFIX + s in meta.labels for s in ("ready", "findings")):
            return
        ident = (meta.head_sha, tuple(sorted(meta.labels)))
        if self._backing_off("heal", key, ident):
            return
        with self.lock:
            if key in self.inflight:
                return
        try:
            me = self.cfg.reviewer_login or self.deps.github.reviewer("clone")
            th = (getattr(self.deps, "threads", None) or Threads)(getattr(self.deps, "runner", None), getattr(self.deps, "scanner", None),
                                                                   lambda: self.cfg.token_for(meta.owner, meta.repo, "post"), Deadline(120, self.clock))
            opened = th.fetch(meta.url, me)
        except Exception as e:  # noqa: BLE001 - cannot tell findings from ready: leave the label alone
            self.log.warning("label not healed, open threads unreadable", step="label_set", pr=key, **self._crash(e))
            self._side("heal", key, ident, False)
            return
        self._side("heal", key, ident, self._label(key, "findings" if opened else "ready"))

    def _author_listed(self, meta) -> bool:
        """Whether the PR author is in ORCH_AUTHOR_LOGINS (`account_matches`: login and account type); such a PR needs no permit."""
        return any(account_matches(a, meta.author, meta.author_type) for a in getattr(self.discovery, "authors", ()))

    def _permit(self, key: str, meta, reviews=None, comments=None) -> str:
        """Discovery's rule on fresh metadata: "" when permitted (author listed in ORCH_AUTHOR_LOGINS, or a maintainer's `/autoreview` review at this head, or a maintainer's comment `/autoreview <sha>` naming it), else the skip reason.
        reviews: the rows the prefetch read (read here only when absent). Both identity checks are `account_matches` (login and account type)."""
        if self._author_listed(meta):
            return ""
        state = self.deps.github.permit_state(meta.owner, meta.repo, meta.number, meta.head_sha, getattr(self.discovery, "permits", ()), "clone", reviews=reviews, comments=comments)
        return "" if state == "head" else "permit for another head" if state == "other" else "not opted in"

    def _prefetch(self, url: str) -> dict:
        """The GitHub reads _consider would make for this URL, done on a worker thread: no state is changed here. Failures are kept and re-raised
        where the read would have happened. The review pages are read only when the PR could be due (a cheaper signal says otherwise: none); an outside PR's
        comments only when its author is not listed and no review permits the head."""
        owner, repo, n = parse_pr_url(url)
        key = f"{owner}/{repo}#{n}".lower()
        pre = {"gen": self.finished.get(key, 0)}
        with self.lock:
            if key in self.inflight:
                return pre
        try:
            meta = pre["meta"] = self.deps.github.pr_meta(owner, repo, n, "clone")
        except Exception as e:  # noqa: BLE001
            pre["meta_err"] = e
            return pre
        if (meta.state == "open" and reviewable(meta.labels, meta.draft, self.log, meta.url) and DISMISS_LABEL not in meta.labels and SKIP_LABEL not in meta.labels and STATE_PREFIX + "error" not in meta.labels
                and self.failed.get(key) != meta.head_sha and self.reviewed.get(key) != meta.head_sha and not self._at_head(key, meta.head_sha)):
            try:
                if url.lower() in self._gated:  # an outside PR: the one read serves the at-head check and the permit check
                    pre["reviews"] = self.deps.github.read_reviews(owner, repo, n, "clone")
                    pre["review"] = self.deps.github.review_at_head(owner, repo, n, meta.head_sha, "clone", self.cfg.reviewer_login, reviews=pre["reviews"])
                    # comments only when the permit is evaluated: not already reviewed at this head, author not listed, no review permit at this head
                    if not pre["review"] and not self._author_listed(meta)                             and permit_state(pre["reviews"], meta.head_sha, getattr(self.discovery, "permits", ())) != "head":
                        pre["comments"] = self.deps.github.read_comments(owner, repo, n, "clone")
                else:
                    pre["review"] = self.deps.github.review_at_head(owner, repo, n, meta.head_sha, "clone", self.cfg.reviewer_login)
            except Exception as e:  # noqa: BLE001
                pre["review_err"] = e
        return pre

    def _at_head(self, key: str, head: str) -> bool:
        """A review at this head was seen on GitHub in the last REVIEW_RECHECK ticks."""
        seen = self.at_head.get(key)
        return bool(seen and seen[0] == head and self.ticks - seen[1] < REVIEW_RECHECK)

    @staticmethod
    def _unreviewable(meta) -> str:
        """Why the PR's own state holds the review back: an agent PR without (only) `agent/done` is `not done`, a human draft is `draft`."""
        return "not done" if agent_labels(meta.labels) else "draft"

    def _cancel_if_stale(self, key: str, url: str, meta) -> None:
        """A review is in flight: stop it when the PR no longer wants it (hub Dismiss = the `review-dismissed` label, closed, draft, `agent/done` gone from an agent PR, or a push).
        Not implemented: `reviewing` removed by someone while `pending` set by someone else; the orchestrator's own label writes (_label, the
        stop path, _heal) look the same on GitHub, so the owner's change cannot be told apart."""
        head = self.heads.get(key)  # one read: the review thread pops it when it finishes
        why = ("closed" if meta.state != "open" else self._unreviewable(meta) if not reviewable(meta.labels, meta.draft, self.log, meta.url) else "dismissed" if DISMISS_LABEL in meta.labels
               else "skipped" if SKIP_LABEL in meta.labels
               else "stale head" if head and meta.head_sha != head else "")
        with self.lock:
            tok = self.cancels.get(key)
            if why and tok and tok.cancel(why):  # False: already asked, or the post began (too late)
                self.log.info("cancel requested", url=url, why=why, head_sha=meta.head_sha[:7])

    def _consider(self, url: str) -> None:
        owner, repo, n = parse_pr_url(url)
        key = f"{owner}/{repo}#{n}".lower()
        self.decided.pop(key, None)  # re-set below only by a stable decision
        fut = self._pre.pop(url, None)
        pre = fut.result() if fut else {}  # waits for this URL's reads
        if pre and pre["gen"] != self.finished.get(key, 0):
            pre = {}  # a review ended since the reads: they are stale, read again
        with self.lock:
            running = key in self.inflight
        if running:
            self._cancel_if_stale(key, url, self.deps.github.pr_meta(owner, repo, n, "clone"))  # one GET per in-flight PR per tick
            self.log.info("skipped", url=url, reason="review already running")
            return
        pm = pre.get("meta")  # a PR that waits (usage hold, capacity) keeps its running sandbox for the review that will adopt it
        if pm and pm.state == "open":
            self._keep(owner, repo, n, pm.head_sha)
        if self.usage_hold > self.clock():
            self.log.info("skipped", url=url, reason="usage limit", next_attempt_s=round(self.usage_hold - self.clock()))
            return
        with self.lock:
            if len(self.inflight) >= self.max_parallel:
                self.seen.setdefault(key, ("", self.clock()))  # the queue wait starts when it first has to wait
                self.log.info("skipped", url=url, reason="at capacity")
                return
        if "meta_err" in pre:
            raise pre["meta_err"]
        meta = pre.get("meta") or self.deps.github.pr_meta(owner, repo, n, "clone")
        self.labels[key] = meta.labels
        err = STATE_PREFIX + "error" in meta.labels
        stale_err = unsure = False
        if key in self.errored and not err and self.failed.get(key) == meta.head_sha:  # the owner removed the label: retry this head
            self.failed.pop(key, None)
            self.errored.discard(key)
            self._status(key, meta.head_sha, ERROR_CONTEXT, "success", "retrying")  # the head is no longer in error
            self.log.info("error label removed, retrying", url=url, head_sha=meta.head_sha[:7])
        # The error label survives a restart (`failed` does not); a new head (failed holds another sha) is reviewed, as the design says.
        why = ("closed" if meta.state != "open" else self._unreviewable(meta) if not reviewable(meta.labels, meta.draft, self.log, meta.url) else "dismissed" if DISMISS_LABEL in meta.labels
               else "skipped" if SKIP_LABEL in meta.labels
               else "failed at this head" if self.failed.get(key) == meta.head_sha
               else "error label" if err and key not in self.failed
               else "reviewed at this head by this process" if self.reviewed.get(key) == meta.head_sha else "")
        if why == "error label" and not self._denied(owner, repo) and self.cfg.post:
            # The label carries no head: it blocks only a head that has the error status. Otherwise it is stale (a restart, then a push): review.
            ident = (meta.head_sha, tuple(sorted(meta.labels)))
            try:
                if self._backing_off("status", key, ident):
                    unsure = True  # the status read keeps failing: the label keeps blocking without a call per tick
                elif not self.deps.github.has_status(owner, repo, meta.head_sha, ERROR_CONTEXT, "error"):
                    why, stale_err = "", True
                    self.log.info("stale error label, reviewing", url=url, head_sha=meta.head_sha[:7])
                    self._side("status", key, ident, True)
                else:
                    self._side("status", key, ident, True)
            except Exception as e:  # noqa: BLE001 - cannot tell: keep the old behaviour (the label blocks)
                step, reason = (e.step, e.reason) if isinstance(e, StepError) else ("clone", "other")
                self.metrics.inc("autoreview_pr_read_failures_total", step=step, reason=reason)
                self.log.warning("error status unreadable, label kept", url=url, **self._crash(e))
                self._side("status", key, ident, False)
                unsure = True
        if not why:
            self._keep(owner, repo, n, meta.head_sha)
        wait = self.backoff[key][2] - self.clock() if key in self.backoff and self.backoff[key][0] == meta.head_sha else 0
        if not why and wait > 0:
            self.seen.pop(key, None)  # not due: no queue wait is running
            self.log.info("skipped", url=url, reason="retry backoff", next_attempt_s=round(wait), head_sha=meta.head_sha[:7])
            return
        if not why and self._at_head(key, meta.head_sha):
            why = "already reviewed at head"
        elif not why:
            if "review_err" in pre:
                raise pre["review_err"]
            if "review" in pre:
                found = pre["review"]
            else:
                found = self.deps.github.review_at_head(owner, repo, n, meta.head_sha, "clone", self.cfg.reviewer_login)
            if found:
                self.at_head[key] = (meta.head_sha, self.ticks)
                why = "already reviewed at head"
        if why:
            self.seen.pop(key, None)  # not due: a capacity timestamp must not reach a later head
            self.log.info("skipped", url=url, reason=why, head_sha=meta.head_sha[:7])
            marked = True
            if why in ("already reviewed at head", "reviewed at this head by this process"):
                marked = self._mark_ready(key, meta)
            if why in ("already reviewed at head", "reviewed at this head by this process") and (not err or stale_err):
                self._heal(key, meta)
            elif why == "failed at this head" and not err:  # the `error` label write failed earlier: the state must not stay false
                ident = (meta.head_sha, tuple(sorted(meta.labels)))
                if not self._backing_off("error", key, ident):
                    self._side("error", key, ident, self._label(key, "error"))
            # Stable: only a change on the PR (which moves `updated_at`) can alter the decision, and its side effect is done or not needed.
            # Not stable (never reaches here, or not marked): running, at capacity, retry backoff, gateway down, read failures, a started review.
            have = self.labels.get(key, ())
            done = marked and (why in ("closed", "draft", "not done", "dismissed", "skipped") or (why == "error label" and not unsure)
                    or (why == "failed at this head" and STATE_PREFIX + "error" in have)
                    or (why in ("already reviewed at head", "reviewed at this head by this process")
                        and ((err and not stale_err) or not self.cfg.post or any(STATE_PREFIX + s in have for s in ("ready", "findings")))))
            if done and self._upd.get(url.lower()):
                self.decided[key] = (self._upd[url.lower()], self.clock())
            return
        if url.lower() in self._gated and (why := self._permit(key, meta, pre.get("reviews"), pre.get("comments"))):
            self.seen.pop(key, None)  # the cached candidate list can hold a PR whose permit review is for an older head
            self.log.info("skipped", url=url, reason=why, head_sha=meta.head_sha[:7])
            # Stable: only a new review, comment or push can permit it, and all move the search `updated_at` (assumed: submitting a review updates the PR's `updated_at`; FULL_PASS_S bounds a miss).
            if self._upd.get(url.lower()):
                self.decided[key] = (self._upd[url.lower()], self.clock())
            return
        first = self.seen.get(key)
        if not first or first[0] not in ("", meta.head_sha):  # no entry, or one from an older real head: the wait starts now
            self.seen[key] = (meta.head_sha, self.clock())
        elif not first[0]:  # first skipped at capacity: the wait includes the capacity wait, bound to this head from now on
            self.seen[key] = (meta.head_sha, first[1])
        if not self.gateway_ok:
            self.log.info("skipped", url=url, reason="gateway unreachable", head_sha=meta.head_sha[:7])
            return
        with self.lock:
            if key in self.inflight or len(self.inflight) >= self.max_parallel:
                return
            self.inflight[key] = None
            self.cancels[key] = CancelToken()
            self.heads[key] = meta.head_sha
            self.metrics.set("autoreview_reviews_in_flight", len(self.inflight))
        self.log.info("started", url=url, head_sha=meta.head_sha[:7])
        t = self.spawn(lambda: self._run(key, url, meta.head_sha, meta))
        with self.lock:
            if key in self.inflight:
                self.inflight[key] = t

    def _clone_try(self, key: str, head: str) -> int:
        n = (self.clone_tries[key][1] if self.clone_tries.get(key, ("",))[0] == head else 0) + 1
        self.clone_tries[key] = (head, n)
        return n

    def _note_retry(self, key: str, head: str) -> None:
        n = (self.backoff[key][1] if key in self.backoff and self.backoff[key][0] == head else 0) + 1  # a new head restarts the count
        self.backoff[key] = (head, n, self.clock() + retry_delay(n))

    def _request_owner(self, key: str, meta, head: str) -> None:
        """A review starts (called from _run on the run thread, after the `reviewing` label and `running` status, before the review): ask
        ORCH_REVIEW_REQUESTED_LOGIN to review, whatever the outcome will be. Skipped when empty, posting off, the author, already requested
        (from the PR read made for this start) or the login has any review at head (one GET). Never raises, never touches the label."""
        login = self.cfg.review_request_login
        if not login or meta is None or not self.cfg.post:
            return
        who = bare_login(login)
        if who == bare_login(meta.author) or who in {bare_login(x) for x in meta.requested}:
            return
        try:
            owner, repo, n = self._split(key)
            if self.deps.github.reviewed_at(owner, repo, n, head, login):
                return
            fail = self.deps.github.request_review(owner, repo, n, login)
        except Exception as e:  # noqa: BLE001
            fail = f"{type(e).__name__}: {e}"
        self.metrics.inc("autoreview_review_requests_total", repo=key.rsplit("#", 1)[0], result="failed" if fail else "requested")
        if fail:
            self.log.warning("review not requested", step="review_request", pr=key, detail=fail)
        else:
            self.log.info("review requested", pr=key, reviewer=login)

    def _mark_ready(self, key: str, meta) -> bool:
        """Level-triggered, from the labels read this tick (owner decision 2026-12-29): a draft PR with exactly the agent label `agent/done` AND
        `automated-review/ready`, reviewed at this head (the caller checks), is marked ready for review (GraphQL `markPullRequestReadyForReview`).
        A failure waits `retry_delay` per (head, labels) like the other side effects. Returns False only while a failed mark is pending, so the
        PR is not treated as settled. Never raises, never touches the labels."""
        if (not self.cfg.post or meta.state != "open" or not meta.draft or agent_labels(meta.labels) != [AGENT_DONE]
                or STATE_PREFIX + "ready" not in meta.labels or DISMISS_LABEL in meta.labels or not meta.node_id):
            return True
        ident = (meta.head_sha, tuple(sorted(meta.labels)))
        if self._backing_off("mark_ready", key, ident):
            return False
        try:
            fail = self.deps.github.mark_ready(meta.owner, meta.node_id)
        except Exception as e:  # noqa: BLE001
            fail = f"{type(e).__name__}: {e}"
        self._side("mark_ready", key, ident, not fail)
        self.metrics.inc("autoreview_mark_ready_total", repo=key.rsplit("#", 1)[0], result="failed" if fail else "marked")
        if fail:
            self.log.warning("not marked ready", step="mark_ready", pr=key, detail=fail)
        else:
            self.log.info("marked ready", pr=key)
        return not fail

    def _run(self, key: str, url: str, head: str = "", meta=None) -> None:
        slug = key.rsplit("#", 1)[0]
        try:
            first = self.seen.pop(key, None)
            if first:
                self.metrics.observe("autoreview_queue_wait_seconds", self.clock() - first[1])
            self.heads[key] = head
            o, r, n = parse_pr_url(url)
            self.names[key] = sandbox_name(f"{o}/{r}", n, head, self.cfg.sandbox_prefix)
            self._label(key, "reviewing")
            self._status(key, head, RUNNING_CONTEXT, "pending", "running")
            self._request_owner(key, meta, head)  # once per started review; never raises
            out = self.review(self.cfg, self.deps, url, self.log)
            head = out.head_sha or head
            if getattr(out, "cancelled", False):  # run_review logged and counted it; nothing is remembered, no `error`, labels stay (the hub owns dismissed)
                self._status(key, head, RUNNING_CONTEXT, "success", "stopped")  # so the hub does not show it as running
            elif out.ok:
                self.reviewed[key] = out.head_sha
                self.failed.pop(key, None)
                self.backoff.pop(key, None)
                if out.posted:
                    found = out.counts.get("critical", 0) + out.counts.get("important", 0)
                    self._label(key, "findings" if found else "ready")
                self._status(key, head, RUNNING_CONTEXT, "success", "done" if out.posted else "dry run")
            elif out.reason in INFRA_REASONS or (out.reason == "clone_failed" and out.head_sha and self._clone_try(key, out.head_sha) < CLONE_TRIES):
                if head:
                    self._note_retry(key, head)
                if out.reason == "usage_limited" and out.resets_at > self.wall():
                    self.usage_hold = max(self.usage_hold, self.clock() + out.resets_at - self.wall())
                self._label(key, "pending")
                self._status(key, head, RUNNING_CONTEXT, "success", "retrying")  # not a failure: the hub must not show one
            else:
                if out.head_sha:
                    self.failed[key] = out.head_sha
                self._label(key, "error")
                self._status(key, head, ERROR_CONTEXT, "error", out.reason)  # binds the error to this head
                self._status(key, head, RUNNING_CONTEXT, "error", out.reason)  # the hub shows it as a failed review
            self.log.info("finished", url=url, ok=out.ok, step=out.step or None, reason=out.reason or None, posted=out.posted,
                          retry=(not out.ok and not getattr(out, "cancelled", False) and self.failed.get(key) != head) or None,
                          cancelled=getattr(out, "cancelled", None) or None, why=getattr(out, "why", None) or None)
        except Exception as e:  # noqa: BLE001 - run_review reports its own failures; this is the last line of defence
            self.log.error("finished", url=url, ok=False, reason="other", **self._crash(e))
            self.metrics.failure(slug, "run", "other")
            self._label(key, "pending")  # not remembered, so it is retried: never left as reviewing
            self._status(key, head, RUNNING_CONTEXT, "success", "retrying")
        finally:
            self.heads.pop(key, None)
            self.finished[key] = self.finished.get(key, 0) + 1
            with self.lock:
                self.inflight.pop(key, None)
                self.cancels.pop(key, None)
                self.metrics.set("autoreview_reviews_in_flight", len(self.inflight))

    def run_forever(self) -> int:
        self.log.info("watching", path=str(self.path) or None, discovery=bool(self.discovery), poll_s=self.poll_s, max_parallel=self.max_parallel, post=self.cfg.post)
        while not self.stop.is_set():
            began = self.clock()
            self.tick()
            self.stop.wait(max(0.0, self.poll_s - (self.clock() - began)))  # a fixed period: the tick's own length is not added to the poll
        self.log.info("stopping", running=len(self.inflight), grace_s=self.grace_s)
        end = self.clock() + self.grace_s
        while self.inflight and self.clock() < end:
            time.sleep(min(0.5, max(end - self.clock(), 0.0)))
        if self.inflight:
            # no `cancelled` count: the process exits before a scrape could read it; the warning below carries the count to the logs
            for key in list(self.inflight):  # abandoned: one whose sandbox keeps running stays `reviewing` (the next start adopts it); the rest are pending
                if self.names.get(key) in self.deps.running:
                    continue
                self._label(key, "pending")
                self._status(key, self.heads.get(key, ""), RUNNING_CONTEXT, "success", "stopped")
            self.log.warning("exiting with reviews running", count=len(self.inflight))  # their sandboxes stay; the next start adopts them
        return 0


def serve_health(watcher: Watcher, port: int):
    """200 while the loop finished a tick within 3 poll intervals, else 503. Returns the server (its thread is a daemon)."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            ok = path == "/healthz" and watcher.healthy()
            code = 200 if ok or path == "/metrics" else (503 if path == "/healthz" else 404)
            body = (watcher.metrics.render().encode() if path == "/metrics" else b"ok\n" if ok else b"stale\n" if code == 503 else b"not found\n")
            self.send_response(code)
            if path == "/metrics":
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # no per-request access log: the probe fires every few seconds
            pass

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
