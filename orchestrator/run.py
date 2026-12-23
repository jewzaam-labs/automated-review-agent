"""One review, start to finish: clone, strip, create, upload, run, collect, validate, post."""
import hashlib
import json
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import clone as clone_mod
from . import outputs
from .deadline import Deadline
from .errors import StepError
from .github import GitHub, parse_pr_url
from .logs import Log
from .sandbox import Sandbox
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


@dataclass
class Deps:
    """Everything that touches the outside world; tests replace these."""
    runner: object
    github: GitHub
    poster: object
    scanner: Scanner
    sleep: object = time.sleep
    clock: object = time.monotonic


@dataclass
class Outcome:
    ok: bool
    step: str = ""
    reason: str = ""
    would_post: str = ""
    counts: dict = field(default_factory=dict)
    posted: bool = False


def sandbox_name(repo: str, pr: int, sha: str) -> str:
    return "ra-" + hashlib.sha256(f"{repo}#{pr}@{sha}".encode()).hexdigest()[:12]


def run_review(cfg: Config, deps: Deps, pr_url: str, log: Log) -> Outcome:
    owner, repo, pr = parse_pr_url(pr_url)
    log = log.bind(repo=f"{owner}/{repo}", pr=pr)
    deadline = Deadline(cfg.deadline_s, deps.clock)
    step = "clone"
    box = None
    run_dir = None
    try:
        t = deps.clock()

        def done(name):
            nonlocal t, step
            now = deps.clock()
            log.info("step done", step=name, seconds=round(now - t, 1))
            t = now

        meta = deps.github.pr_meta(owner, repo, pr)
        log = log.bind(head_sha=meta.head_sha[:7])
        run_id = time.strftime("%Y%m%dT%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]
        run_dir = cfg.work_dir / run_id
        stage = run_dir / "stage"
        repo_dir = clone_mod.clone(deps.runner, log, deps.scanner, meta, cfg.token, stage)
        done("clone")
        step = "strip"
        removed = clone_mod.strip_agent_config(repo_dir)
        log.info("agent config stripped", removed=removed)
        done("strip")

        name = sandbox_name(f"{owner}/{repo}", pr, meta.head_sha)
        box = Sandbox(deps.runner, log, deps.scanner, deadline, name, cfg.image, cfg.provider, cfg.policy, cfg.gateway, deps.sleep, cfg.poll_s)
        step = "create"
        box.check_gateway()
        box.create()
        done("create")
        step = "upload"
        box.upload(repo_dir)
        done("upload")

        step = "run"
        attempt = uuid.uuid4().hex[:12]
        rlog = log.bind(attempt=attempt)
        box.log = rlog
        box.start_recipe(attempt, f"{owner}/{repo}", pr, meta.base_ref)
        rlog.info("recipe started")
        box.wait(attempt)
        done("run")

        step = "collect"
        box.read_stats(cfg.max_out_bytes)
        raw = box.fetch_tar(cfg.max_out_bytes)
        out = run_dir / "out"
        names = outputs.extract(raw, out, cfg.max_out_bytes)
        log.info("outputs extracted", files=len(names))
        done("collect")

        step = "validate"
        findings, counts = outputs.validate(out, pr)
        log.info("outputs valid", findings=sum(counts.values()), by_severity=json.dumps(counts))
        done("validate")

        step = "post"
        payload = deps.poster.build(meta.url, meta.head_sha, findings, cfg.token, run_dir / "poster")
        text = json.dumps(payload)
        hit = deps.scanner.hit(text)
        if hit:
            raise StepError("post", "secret_scan_hit", f"the review to post matched the secret scan ({hit}); nothing posted")
        would = run_dir / "would-post.json"
        would.write_text(json.dumps(payload, indent=1), encoding="utf-8")
        outcome = Outcome(True, would_post=str(would), counts=counts)
        if cfg.post:
            deps.poster.post(meta.url, meta.head_sha, findings, cfg.token, run_dir / "poster")
            state = deps.github.review_at_head(owner, repo, pr, meta.head_sha)
            if not state:
                raise StepError("post", "post_not_visible", "post-review.py exited 0 but GitHub shows no review at the head commit")
            outcome.posted = True
            log.info("review posted", state=state)
        else:
            log.info("dry run: nothing posted", would_post=str(would))
        done("post")
        return outcome
    except StepError as e:
        return _fail(log, e)
    except KeyboardInterrupt:
        return _fail(log, StepError(step, "other", "interrupted"))
    except Exception as e:  # noqa: BLE001 - anything unrecognised is `other`, logged with its type
        return _fail(log, StepError(step, "other", f"unexpected {type(e).__name__}"))
    finally:
        if box and not cfg.keep_sandbox:
            box.delete()
        elif box:
            log.info("sandbox kept", sandbox=box.name)
        if run_dir and not cfg.keep_sandbox:
            shutil.rmtree(run_dir / "stage", ignore_errors=True)  # the untrusted clone


def _fail(log: Log, e: StepError) -> Outcome:
    log.error("step failed", step=e.step, reason=e.reason, detail=e.detail, tail=tail_lines("\n".join(e.tail), log.scanner) if e.tail else None)
    return Outcome(False, e.step, e.reason)
