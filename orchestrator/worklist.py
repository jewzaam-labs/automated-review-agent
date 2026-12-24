"""Worklist mode: every tick re-read a file of PR URLs (a mounted ConfigMap) and review each listed PR whose head has no automated review yet.

Not ported from the laptop flow (see docs/phase2-orchestrator-oneshot.md): candidate search (the owner lists the PRs), stack order (list order is
review order), the opt-in label and workflow gate, the on-disk backoff (an in-memory failed-head memory replaces it), commit statuses, labels."""
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .errors import StepError
from .github import PR_URL, parse_pr_url
from .run import run_review
from .scan import tail_lines

DEFAULT_OWNERS = ("jewzaam", "jewzaam-labs", "thelenorith")
# The retry policy, in one place. INFRA_REASONS are the platform's fault: retried forever with exponential backoff, never remembered.
# clone_failed mixes a flaky git fetch with deterministic causes: CLONE_TRIES per head (with the same backoff), then remembered.
# Every other reason is deterministic or expensive: remembered per head in `failed`.
INFRA_REASONS = ("sandbox_create_failed", "upload_failed", "gateway_unreachable", "github_api_error")
CLONE_TRIES = 3
BACKOFF_BASE_S, BACKOFF_MAX_S = 60.0, 1800.0


def retry_delay(failures: int) -> float:
    """Seconds to wait after the n-th consecutive failure at one head: 1 min, 2, 4, ... capped at 30 min."""
    return min(BACKOFF_BASE_S * 2 ** (failures - 1), BACKOFF_MAX_S)


DISMISS_LABEL = "review-dismissed"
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
                 review=run_review, clock=time.monotonic, spawn=None):
        self.cfg, self.deps, self.log, self.path = cfg, deps, log, path
        self.owners, self.poll_s, self.max_parallel, self.grace_s = tuple(owners), poll_s, max(1, max_parallel), grace_s
        self.review, self.clock = review, clock
        deps.github.beat = self._beat  # every finished GitHub request on the tick thread is progress (a PR with many pages is slow, not stuck)
        self.spawn = spawn or self._thread
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.inflight = {}   # key -> thread; guarded by lock
        self.failed = {}     # key -> head sha of a review that failed with a step error (not retried until the head changes)
        self.reviewed = {}   # key -> head sha this process already reviewed (a dry run posts nothing, so GitHub cannot say)
        self.clone_tries = {}  # key -> (head sha, clone_failed count at that head)
        self.backoff = {}    # key -> (head sha, consecutive retryable failures at that head, clock time of the next attempt)
        self._tick_thread = None
        self.last_tick = clock()  # liveness: the process counts as alive for a full window after start

    @staticmethod
    def _thread(fn):
        t = threading.Thread(target=fn, daemon=True)  # daemon: a stop must not wait for a review (it runs detached in its sandbox)
        t.start()
        return t

    def _beat(self) -> None:
        if threading.get_ident() == self._tick_thread:  # review threads call GitHub too; they must not mask a stuck tick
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

    def tick(self) -> None:
        self._tick_thread = threading.get_ident()
        self.last_tick = self.clock()  # liveness is progress through the list, not the length of a whole tick
        text = self._read()
        if text is not None:
            urls, skipped = parse_worklist(text, self.owners)
            for no, why in skipped:
                self.log.warning("skipped", line=no, reason=why)
            self.log.info("listed", count=len(urls))
            for url in urls:
                if self.stop.is_set():
                    break
                self.last_tick = self.clock()
                try:
                    self._consider(url)
                except StepError as e:  # reading the PR or its reviews failed: retried next tick
                    self.log.warning("skipped", url=url, reason="cannot read the pull request", why=e.reason, detail=e.detail)
                except Exception as e:  # noqa: BLE001 - one bad entry must not stop the loop
                    self.log.error("skipped", url=url, reason="unexpected error", **self._crash(e))
        self.last_tick = self.clock()

    def _consider(self, url: str) -> None:
        owner, repo, n = parse_pr_url(url)
        key = f"{owner}/{repo}#{n}".lower()
        with self.lock:
            if key in self.inflight:
                self.log.info("skipped", url=url, reason="review already running")
                return
            if len(self.inflight) >= self.max_parallel:
                self.log.info("skipped", url=url, reason="at capacity")
                return
        meta = self.deps.github.pr_meta(owner, repo, n, "clone")
        why = ("closed" if meta.state != "open" else "draft" if meta.draft else "dismissed" if DISMISS_LABEL in meta.labels
               else "failed at this head" if self.failed.get(key) == meta.head_sha
               else "reviewed at this head by this process" if self.reviewed.get(key) == meta.head_sha else "")
        wait = self.backoff[key][2] - self.clock() if key in self.backoff and self.backoff[key][0] == meta.head_sha else 0
        if not why and wait > 0:
            self.log.info("skipped", url=url, reason="retry backoff", next_attempt_s=round(wait), head_sha=meta.head_sha[:7])
            return
        if not why and self.deps.github.review_at_head(owner, repo, n, meta.head_sha, "clone", self.cfg.reviewer_login):
            why = "already reviewed at head"
        if why:
            self.log.info("skipped", url=url, reason=why, head_sha=meta.head_sha[:7])
            return
        with self.lock:
            if key in self.inflight or len(self.inflight) >= self.max_parallel:
                return
            self.inflight[key] = None
        self.log.info("started", url=url, head_sha=meta.head_sha[:7])
        t = self.spawn(lambda: self._run(key, url, meta.head_sha))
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

    def _run(self, key: str, url: str, head: str = "") -> None:
        try:
            out = self.review(self.cfg, self.deps, url, self.log)
            head = out.head_sha or head
            if out.ok:
                self.reviewed[key] = out.head_sha
                self.failed.pop(key, None)
                self.backoff.pop(key, None)
            elif out.reason in INFRA_REASONS or (out.reason == "clone_failed" and out.head_sha and self._clone_try(key, out.head_sha) < CLONE_TRIES):
                if head:
                    self._note_retry(key, head)
            elif out.head_sha:
                self.failed[key] = out.head_sha
            self.log.info("finished", url=url, ok=out.ok, step=out.step or None, reason=out.reason or None, posted=out.posted,
                          retry=(not out.ok and self.failed.get(key) != head) or None)
        except Exception as e:  # noqa: BLE001 - run_review reports its own failures; this is the last line of defence
            self.log.error("finished", url=url, ok=False, reason="other", **self._crash(e))
        finally:
            with self.lock:
                self.inflight.pop(key, None)

    def run_forever(self) -> int:
        self.log.info("watching", path=str(self.path), poll_s=self.poll_s, max_parallel=self.max_parallel, post=self.cfg.post)
        while not self.stop.is_set():
            self.tick()
            self.stop.wait(self.poll_s)
        self.log.info("stopping", running=len(self.inflight), grace_s=self.grace_s)
        end = self.clock() + self.grace_s
        while self.inflight and self.clock() < end:
            time.sleep(min(0.5, max(end - self.clock(), 0.0)))
        if self.inflight:
            self.log.warning("exiting with reviews running", count=len(self.inflight))  # their sandboxes stay; the next start reviews again
        return 0


def serve_health(watcher: Watcher, port: int):
    """200 while the loop finished a tick within 3 poll intervals, else 503. Returns the server (its thread is a daemon)."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            ok = self.path.split("?")[0] == "/healthz" and watcher.healthy()
            code = 200 if ok else (503 if self.path.split("?")[0] == "/healthz" else 404)
            body = b"ok\n" if ok else b"stale\n" if code == 503 else b"not found\n"
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # no per-request access log: the probe fires every few seconds
            pass

    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
