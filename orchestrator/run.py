"""One review, start to finish: clone, strip, create, upload, run, collect, validate, post."""
import hashlib
import json
import shutil
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from . import clone as clone_mod
from . import outputs
from . import related as related_mod
from .cancel import Cancelled, CancelToken
from .deadline import Deadline
from .errors import StepError
from .github import GitHub, parse_pr_url
from .logs import Log
from .metrics import REVIEW_STEPS, Metrics
from .turns import Tracker
from .kube import clear_orphan_cr
from .sandbox import WATCH_PREFIX, Sandbox
from .threads import Threads
from .scan import Scanner, tail_lines


@dataclass
class Config:
    token: str
    work_dir: Path
    image: str
    provider: str
    policy: str
    gateway: str = ""
    deadline_s: float = 7200
    max_out_bytes: int = 50 * 1024 * 1024
    poll_s: float = 30
    keep_sandbox: bool = False
    post: bool = False
    plugin_dir: str = "/opt/jewzaam-reviews"
    reviewer_login: str = ""  # the account whose reviews and threads count; empty = the token's own user
    review_request_login: str = ""  # ORCH_REVIEW_REQUESTED_LOGIN: asked to review when a review starts (watch mode, post on)
    cleanup: bool = False  # watch mode: remove the whole run directory after each review
    sandbox_prefix: str = "ra-"  # one-shot and by-hand runs; the watch Deployment uses `rw-` so its reaper never touches anyone else's sandbox
    token_expires_at: object = None  # unix time of the token's expiry from ORCH_GITHUB_TOKEN_EXPIRES_AT; the fallback for the expiry gauge
    allowed_owners: tuple = ()  # ORCH_ALLOWED_OWNERS: the only owners whose submodules and related repos are cloned
    context_max_bytes: int = 1024 ** 3  # ORCH_CONTEXT_MAX_BYTES: total size of the related repos' files; a repo that would pass it is skipped (by size, never by count)
    orphan_cr: str = "dry-run"  # ORCH_ORPHAN_CR_REAP off|dry-run|on: delete a Sandbox CR the gateway has no record of, only after a create got AlreadyExists (kube.clear_orphan_cr)
    prometheus_url: str = ""  # ORCH_PROMETHEUS_URL: while a usage-limit hold is active, polled (once per 60 s) to lift it early; empty = off
    tokens: object = None  # GitHub App provider (appauth.AppTokens): when set, `token` is unused and every use asks token_for() at call time

    def token_for(self, owner: str, repo: str, step: str = "clone") -> str:
        """The GitHub token to use NOW for this repository: a fresh installation token (App) or the static PAT."""
        return self.tokens.token(owner, repo, step) if self.tokens is not None else self.token


@dataclass
class Deps:
    """Everything that touches the outside world; tests replace these."""
    runner: object
    github: GitHub
    poster: object
    scanner: Scanner
    sleep: object = time.sleep
    clock: object = time.monotonic
    threads: object = None  # factory (runner, scanner, token, deadline) -> Threads; None = the real one
    metrics: object = None  # a Metrics; None = a throwaway one (one-shot runs expose nothing)
    live: set = field(default_factory=set)  # names of the sandboxes this process is using now (the reaper never touches them)
    running: set = field(default_factory=set)  # live names whose sandbox exists and holds the review (adopted, or created): a shutdown leaves those to the next process
    oci_http: object = None  # (url, headers) -> (status, body) for the GHCR label lookup; None = the real one
    kube: object = None  # kube.Kube (in-cluster service account) or None: without it an orphan CR is never touched
    turns: object = None  # a turns.Tracker, shared so the last-seen utilization survives between reviews; None = a throwaway one
    cancels: dict = field(default_factory=dict)  # PR key (owner/repo#n, lower case) -> CancelToken of the review in flight; the watcher sets them


@dataclass
class Outcome:
    ok: bool
    step: str = ""
    reason: str = ""
    would_post: str = ""
    counts: dict = field(default_factory=dict)
    posted: bool = False
    head_sha: str = ""
    replied: int = 0
    cancelled: bool = False  # stopped on request (not a failure: no reason, no step); `why` is dismissed|closed|draft|not done|stale head
    why: str = ""
    resets_at: float = 0.0  # usage_limited: epoch seconds the limit lifts (0 = unknown)


def sandbox_name(repo: str, pr: int, sha: str, prefix: str = "ra-") -> str:
    return prefix + hashlib.sha256(f"{repo}#{pr}@{sha}".encode()).hexdigest()[:12]


def run_review(cfg: Config, deps: Deps, pr_url: str, log: Log) -> Outcome:
    owner, repo, pr = parse_pr_url(pr_url)
    log = log.bind(repo=f"{owner}/{repo}", pr=pr)
    deadline = Deadline(cfg.deadline_s, deps.clock)
    m = deps.metrics or Metrics()
    tr = deps.turns or Tracker(m)
    recorded = False  # the turns and costs of this review are in the metrics
    slug = f"{owner}/{repo}"
    tok = getattr(deps, "cancels", {}).get(f"{owner}/{repo}#{pr}".lower()) or CancelToken()
    step = "clone"
    head_sha = ""
    box = None
    run_dir = None
    open_step = True  # a step is running (the first, clone, starts at once): its duration is recorded when it fails too

    def failed_step_seconds():
        if open_step and step in REVIEW_STEPS:
            m.observe("autoreview_review_duration_seconds", deps.clock() - t, repo=slug, step=step)
    try:
        t = deps.clock()

        def done(name):
            nonlocal t, step, open_step
            open_step = False
            now = deps.clock()
            log.info("step done", step=name, seconds=round(now - t, 1))
            if name in REVIEW_STEPS:
                m.observe("autoreview_review_duration_seconds", now - t, repo=slug, step=name)
            t = now

        def begin(name):
            nonlocal step, open_step
            tok.commit() if name == "post" else tok.check()  # step boundary, before the step is entered so a cancel reports the finished step; `post` is the point of no return
            step, open_step = name, True
            log.info("step start", step=name)

        meta = deps.github.pr_meta(owner, repo, pr)
        head_sha = meta.head_sha
        tok.check()
        log = log.bind(head_sha=meta.head_sha[:7])
        me = cfg.reviewer_login or deps.github.reviewer("clone")
        th = (deps.threads or Threads)(deps.runner, deps.scanner, lambda: cfg.token_for(owner, repo, "post"), deadline)
        # Findings of earlier reviews still open as threads (laptop flow: `pr-autoreview-threads.py fetch`); a failed read stops the review, never "no threads".
        prior = th.fetch(meta.url, me)
        log.info("open finding threads", count=len(prior))
        name = sandbox_name(f"{owner}/{repo}", pr, meta.head_sha, cfg.sandbox_prefix)
        attempt = run_id = name  # derived: the run dir and the recipe's status token are the same after a restart. The review's own `(run ...)` id is made inside the sandbox
        log = log.bind(run_id=run_id)
        run_dir = cfg.work_dir / run_id
        shutil.rmtree(run_dir, ignore_errors=True)  # a dead process's leftovers
        stage = run_dir / "stage"
        repo_dir = clone_mod.clone(deps.runner, log, deps.scanner, meta, cfg.token_for(owner, repo, "clone"), stage, deadline)
        admit = related_mod.make_admit(lambda o, r: deps.github.get(f"/repos/{o}/{r}", "clone"), f"{owner}/{repo}", log)
        subs = clone_mod.init_submodules(deps.runner, log, deps.scanner, repo_dir, owner, lambda o, r: cfg.token_for(o, r, "clone"), cfg.allowed_owners, deadline,
                                         admit=admit)
        if subs["initialised"] or subs["skipped"]:
            clone_mod.check_no_credentials(repo_dir / ".git", cfg.token_for(owner, repo, "clone"), deps.scanner)  # .git/modules too
            log.info("submodules", initialised=subs["initialised"], skipped=json.dumps(subs["skipped"]))
        ctx_in = run_dir / "ctx-in"
        context = ctx_in / "context"
        related = related_mod.build_context(deps.runner, log, deps.scanner, lambda o, r: cfg.token_for(o, r, "clone"), cfg.allowed_owners, repo_dir,
                                            f"{owner}/{repo}", context, deadline, cfg.context_max_bytes, admit, deps.oci_http or related_mod.ghcr_http)
        done("clone")
        begin("strip")
        removed = clone_mod.strip_agent_config(repo_dir)  # submodule trees are inside repo_dir
        if related:
            removed += clone_mod.strip_agent_config(context)
        log.info("agent config stripped", removed=removed)
        done("strip")

        log = log.bind(sandbox=name)  # the failure line must carry what the other lines carry
        box = Sandbox(deps.runner, log, deps.scanner, deadline, name, cfg.image, cfg.provider, cfg.policy, cfg.gateway, deps.sleep, cfg.poll_s, tok)
        if deps.kube is not None and cfg.sandbox_prefix == WATCH_PREFIX:  # `ra-` one-shot and by-hand runs never touch a CR
            box.on_exists = lambda started: clear_orphan_cr(deps.kube, box.listed, name, cfg.orphan_cr, started, log, m)
        begin("create")
        deps.live.add(name)  # before create: the reaper compares after listing, so a sandbox it can see is already protected
        try:
            box.check_gateway()
        except StepError:
            m.set("autoreview_gateway_up", 0)
            raise
        m.set("autoreview_gateway_up", 1)
        prior_path = ""
        prior_file = run_dir / "prior.json"
        if prior:
            prior_file.parent.mkdir(parents=True, exist_ok=True)
            prior_file.write_text(json.dumps(prior), encoding="utf-8")
        # A sandbox of this name whose recipe a dead process started and that still runs (or finished): wait for it, collect, post.
        # Not with --keep-sandbox: it leaves finished sandboxes behind and a forced re-review must run again.
        adopted = not cfg.keep_sandbox and box.adoptable(attempt)
        if adopted:
            log.info("adopted running sandbox", step="run")
        else:
            t_create = deps.clock()
            try:
                box.create()
            finally:  # the slow failures are the ones an operator needs to see
                m.observe("autoreview_sandbox_create_seconds", deps.clock() - t_create)
        deps.running.add(name)  # from here the sandbox is the review: a shutdown leaves it to the next process
        done("create")
        if not adopted:
            begin("upload")
            box.upload(repo_dir)
            if related:
                box.upload_context(context)
            if prior:
                stage_prior = run_dir / "prior-in"
                stage_prior.mkdir()
                shutil.copyfile(prior_file, stage_prior / "prior.json")
                prior_path = box.upload_prior(stage_prior)
            done("upload")

        begin("run")
        log = log.bind(attempt=attempt)
        box.log = log
        if not adopted:
            box.start_recipe(attempt, f"{owner}/{repo}", pr, meta.base_ref, prior_path)
            log.info("recipe started")
        box.wait(attempt)
        done("run")

        begin("collect")
        box.read_stats(cfg.max_out_bytes)
        raw = box.fetch_tar(cfg.max_out_bytes)
        out = run_dir / "out"
        names = outputs.extract(raw, out, cfg.max_out_bytes)
        log.info("outputs extracted", files=len(names))
        tr.record_review(out, log)
        recorded = True
        done("collect")

        begin("validate")
        findings, counts = outputs.validate(out, pr)
        match = out / "match.json"
        if prior and not match.is_file():  # without it the findings already open in threads would be posted again
            raise StepError("validate", "outputs_missing", "threads are open but the sandbox returned no match.json")
        dropped = outputs.drop_context(findings, f"/sandbox/source/{repo}")
        if dropped:
            counts = outputs.count_severities(findings)
            log.info("findings on related code dropped", count=dropped)
        log.info("outputs valid", findings=sum(counts.values()), by_severity=json.dumps(counts))
        for why in outputs.local_fallbacks(findings):  # the only place the reason is visible: the sandbox log is not kept
            log.warning("local model not used", reason=why)
        done("validate")

        begin("post")
        replies = run_dir / "replies.json"
        if prior:
            log.info("threads filtered", detail=th.filter(findings, match, prior_file, replies))
            counts = outputs.count_severities(findings)  # what is posted, not what the sandbox produced
        payload = deps.poster.build(meta.url, meta.head_sha, findings, cfg.token_for(owner, repo, "post"), run_dir / "poster", timeout=deadline.cap(300), log=log)
        text = json.dumps(payload)
        hit = deps.scanner.hit(text)
        if hit:
            raise StepError("post", "secret_scan_hit", f"the review to post matched the secret scan ({hit}); nothing posted")
        would = run_dir / "would-post.json"
        would.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        outcome = Outcome(True, would_post=str(would), counts=counts, head_sha=head_sha)
        if cfg.post:
            deps.poster.post(meta.url, meta.head_sha, findings, cfg.token_for(owner, repo, "post"), run_dir / "poster", timeout=deadline.cap(300), log=log)
            state = None
            ident = deps.github.identity
            run_tag = outputs.run_tag(findings)
            if ident is not None and not ident.explicit and run_tag:  # verify our own post by its run tag: the only way the real login is learned
                hit = deps.github.review_by_run(owner, repo, pr, meta.head_sha, run_tag)
                if hit:
                    state = hit[0]
                    if ident.learn(hit[1], f"run tag {run_tag}"):
                        log.info("app identity", slug_login=ident.slug_login(), observed_login=ident.observed)
            state = state or deps.github.review_at_head(owner, repo, pr, meta.head_sha, "post", cfg.reviewer_login)
            if not state:
                raise StepError("post", "post_not_visible", "post-review.py exited 0 but GitHub shows no review at the head commit")
            outcome.posted = True
            m.inc("autoreview_reviews_total", repo=slug, result="posted")
            for sev, n in counts.items():
                m.inc("autoreview_findings_total", n, repo=slug, severity=sev)
            log.info("review posted", state=state)
            outcome.replied = _rebut(log, deps, th, meta.url, replies)
        else:
            log.info("dry run: nothing posted", would_post=str(would))
        done("post")
        return outcome
    except Cancelled as e:  # first: it is no failure
        failed_step_seconds()  # a stop mid-step is a sample of that step too, or the histogram favours reviews that completed
        m.inc("autoreview_reviews_total", repo=slug, result="cancelled")
        log.info("cancelled", why=e.why, step=step)
        return Outcome(False, head_sha=head_sha, cancelled=True, why=e.why)
    except StepError as e:
        failed_step_seconds()
        m.failure(slug, e.step, e.reason)
        return _fail(log, e, head_sha)
    except KeyboardInterrupt:
        m.inc("autoreview_reviews_total", repo=slug, result="cancelled")
        return _fail(log, StepError(step, "other", "interrupted"), head_sha)
    except Exception as e:  # noqa: BLE001 - anything unrecognised is `other`: its type in the detail, the traceback as a scanned, capped tail
        failed_step_seconds()
        m.failure(slug, step, "other")
        return _fail(log, StepError(step, "other", f"unexpected {type(e).__name__}", traceback.format_exc().splitlines()[-15:]), head_sha)
    finally:
        if box and box.created and not recorded:  # failed or cancelled: the spend happened anyway
            lost = Path(tempfile.mkdtemp())
            try:
                outputs.extract(box.fetch_turns(), lost, 4 * 1024 * 1024)
            except Exception as e:  # noqa: BLE001 - nothing came back: record_review counts it
                log.warning("turn data not extracted", step="collect", detail=type(e).__name__ + (f": {e.reason}" if isinstance(e, StepError) else ""))
            tr.record_review(lost, log)
            shutil.rmtree(lost, ignore_errors=True)
        if box and not cfg.keep_sandbox:
            box.delete()
        elif box:
            log.info("sandbox kept", sandbox=box.name)
        if run_dir and not cfg.keep_sandbox:  # the untrusted clone always; the whole run dir too in watch mode, or the pod's /work fills up (one-shot keeps would-post.json)
            # a dry run keeps would-post.json, the file it reports; a failed run has none, so its dir goes too
            whole = cfg.cleanup and (cfg.post or not (run_dir / "would-post.json").exists())
            shutil.rmtree(run_dir if whole else run_dir / "stage", ignore_errors=True)
            shutil.rmtree(run_dir / "ctx-in", ignore_errors=True)  # the related repos: untrusted too
        if box and not cfg.keep_sandbox:
            deps.live.discard(box.name)  # after the delete: until then the reaper must leave it alone
            deps.running.discard(box.name)


def _rebut(log: Log, deps: Deps, th, url: str, replies) -> int:
    """After the review is visible: post the rebuttals the filter allowed (a failure here never undoes the review)."""
    try:
        todo = json.loads(replies.read_text(encoding="utf-8")) if replies.is_file() else []
        if not todo:
            return 0
        hit = deps.scanner.hit(json.dumps(todo))
        if hit:
            log.warning("rebuttals not posted", reason="secret_scan_hit", detail=f"the text matched the secret scan ({hit})")
            return 0
        th.reply(url, replies)
        log.info("rebuttals posted", threads=len(todo))
        return len(todo)
    except StepError as e:
        log.warning("rebuttals not posted", step=e.step, reason=e.reason, detail=e.detail, tail=e.tail or None)
    except (OSError, ValueError, TypeError) as e:
        log.warning("rebuttals not posted", reason="other", detail=f"cannot read replies.json: {type(e).__name__}")
    return 0


def _fail(log: Log, e: StepError, head_sha: str = "") -> Outcome:
    log.error("step failed", step=e.step, reason=e.reason, detail=e.detail, tail=tail_lines("\n".join(e.tail), log.scanner) if e.tail else None)
    return Outcome(False, e.step, e.reason, head_sha=head_sha, resets_at=e.resets_at)
