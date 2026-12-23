import argparse
import os
import signal
import sys
from pathlib import Path

from .github import GitHub, parse_pr_url
from .logs import Log
from .post import Poster
from .proc import Runner
from .run import Config, Deps, run_review
from .scan import Scanner
from .worklist import DEFAULT_OWNERS, Watcher, serve_health


def _env(name, default=""):
    return os.environ.get(name, default)


def _num(name, default, cast, problems, minimum=0):
    """A numeric ORCH_* setting: unset or empty is the default; text that is not a number (or is below the minimum) is a configuration problem, not a traceback."""
    raw = _env(name).strip()
    if not raw:
        return default
    try:
        v = cast(raw)
    except ValueError:
        problems.append(f"{name} (not a number)")
        return default
    if v < minimum:
        problems.append(f"{name} (below {minimum})")
        return default
    return v


def _flag(name, default: bool) -> bool:
    raw = _env(name).strip().lower()
    return default if not raw else raw not in ("0", "false", "no", "off")


def main(argv=None, deps=None, stream=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m orchestrator",
                                 description="Review one pull request (--pr) or a worklist of them (--watch) in OpenShell sandboxes.")
    ap.add_argument("--pr", default="", help="https://github.com/<owner>/<repo>/pull/<n>")
    ap.add_argument("--watch", default=_env("ORCH_WATCH_FILE"), help="file of PR urls, re-read every ORCH_POLL_S seconds (env ORCH_WATCH_FILE)")
    ap.add_argument("--post", action="store_true", help="post the review (one-shot default: dry run, writes would-post.json only; watch default: post, ORCH_POST=0 for a dry run)")
    ap.add_argument("--keep-sandbox", action="store_true")
    ap.add_argument("--work-dir", default=_env("ORCH_WORK_DIR") or os.path.join(os.path.expanduser("~"), "orchestrator-work"))
    ap.add_argument("--image", default=_env("OPENSHELL_IMAGE"))
    ap.add_argument("--provider", default=_env("OPENSHELL_PROVIDER"))
    ap.add_argument("--policy", default=_env("OPENSHELL_POLICY"))
    ap.add_argument("--gateway", default=_env("OPENSHELL_GATEWAY"))
    ap.add_argument("--deadline-s", type=float, default=None)
    ap.add_argument("--max-out-bytes", type=int, default=None)
    a = ap.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    scanner = Scanner([token, _env("CLAUDE_CODE_OAUTH_TOKEN"), _env("ANTHROPIC_API_KEY")])
    log = Log(scanner, stream or sys.stdout)
    problems = []
    deadline_s = a.deadline_s if a.deadline_s is not None else _num("ORCH_DEADLINE_S", 7200.0, float, problems, 1)
    max_out = a.max_out_bytes if a.max_out_bytes is not None else _num("ORCH_MAX_OUT_BYTES", 50 * 1024 * 1024, int, problems, 1)
    recipe_poll_s = _num("ORCH_POLL_INTERVAL_S", 30.0, float, problems, 0.1)
    poll_s = _num("ORCH_POLL_S", 60.0, float, problems, 1)
    max_parallel = _num("ORCH_MAX_PARALLEL", 2, int, problems, 1)
    health_port = _num("ORCH_HEALTH_PORT", 8080, int, problems, 0)
    grace_s = _num("ORCH_GRACE_S", 25.0, float, problems, 0)
    problems += [n for n, v in (("GITHUB_TOKEN", token), ("--image/OPENSHELL_IMAGE", a.image), ("--provider/OPENSHELL_PROVIDER", a.provider),
                                ("--policy/OPENSHELL_POLICY", a.policy)) if not v]
    if a.watch and a.pr:
        problems.append("--pr and --watch together")
    elif a.watch:
        pass
    else:
        try:
            parse_pr_url(a.pr)
        except ValueError as e:
            problems.append(f"--pr or --watch ({e})")
    owners = tuple(o.strip() for o in _env("ORCH_ALLOWED_OWNERS").split(",") if o.strip()) or DEFAULT_OWNERS
    if problems:
        log.error("configuration incomplete", missing=problems)
        return 2
    post = (a.post or _flag("ORCH_POST", True)) if a.watch else a.post
    cfg = Config(token, Path(a.work_dir), a.image, a.provider, a.policy, a.gateway, deadline_s, max_out,
                 recipe_poll_s, a.keep_sandbox, post, _env("REVIEWS_PLUGIN_DIR", "/opt/jewzaam-reviews"), _env("ORCH_REVIEWER_LOGIN"))
    cfg.cleanup = bool(a.watch)
    if deps is None:
        runner = Runner()
        deps = Deps(runner, GitHub(token), Poster(runner, scanner, cfg.plugin_dir), scanner)
    if a.watch:
        return _watch(cfg, deps, log, a.watch, owners, poll_s, max_parallel, grace_s, health_port)
    out = run_review(cfg, deps, a.pr, log)
    log.info("result", ok=out.ok, step=out.step or None, reason=out.reason or None, posted=out.posted,
             would_post=out.would_post or None, findings=sum(out.counts.values()) if out.ok else None)
    if out.ok:
        print(scanner.line(f"ok: {sum(out.counts.values())} finding(s) {out.counts}; " + ("posted" if out.posted else f"dry run, payload in {out.would_post}")), file=sys.stderr)
    else:
        print(f"failed: step={out.step} reason={out.reason}", file=sys.stderr)
    return 0 if out.ok else 1


def _watch(cfg, deps, log, path, owners, poll_s, max_parallel, grace_s, health_port) -> int:
    w = Watcher(cfg, deps, log, path, owners, poll_s, max_parallel, grace_s)
    if health_port:
        try:
            serve_health(w, health_port)
        except OSError as e:  # the probe would kill the pod anyway; say why
            log.error("health endpoint not started", port=health_port, detail=type(e).__name__)
            return 2
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: w.stop.set())
    return w.run_forever()
