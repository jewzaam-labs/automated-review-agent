import argparse
import os
import signal
import sys
from pathlib import Path

from .appauth import AppTokens
from .discover import Discovery, owner_ok, parse_logins
from .github import AppIdentity, GitHub, parse_pr_url
from .logs import Log
from .metrics import Metrics, parse_config_expiry
from .turns import Tracker
from . import quota
from .post import ON_BEHALF_OF, Poster
from .proc import Runner
from .run import Config, Deps, run_review
from .kube import Kube
from .sandbox import WATCH_PREFIX
from .scan import Scanner
from .worklist import DEFAULT_OWNERS, Watcher, serve_health


def _env(name, default=""):
    return os.environ.get(name, default)


def _num(name, default, cast, problems, minimum=0, maximum=None, raw=None):
    """A numeric setting (ORCH_* env, or `raw` from a flag): unset or empty is the default; text that is not a finite number, or is outside minimum..maximum, is a configuration problem, not a traceback."""
    raw = (_env(name) if raw is None else str(raw)).strip()
    if not raw:
        return default
    try:
        v = cast(raw)
    except (ValueError, OverflowError):
        problems.append(f"{name} (not a number)")
        return default
    if v != v or v in (float("inf"), float("-inf")):
        problems.append(f"{name} (not finite)")
        return default
    if v < minimum or (maximum is not None and v > maximum):
        problems.append(f"{name} (outside {minimum}..{maximum if maximum is not None else 'any'})")
        return default
    return v


def _flag(name, default: bool) -> bool:
    raw = _env(name).strip().lower()
    return default if not raw else raw not in ("0", "false", "no", "off")


def main(argv=None, deps=None, stream=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m orchestrator",
                                 description="Review one pull request (--pr) or a worklist of them (--watch) in OpenShell sandboxes.")
    ap.add_argument("--pr", default="", help="https://github.com/<owner>/<repo>/pull/<n>")
    ap.add_argument("--watch", default="", help="file of PR urls, re-read every ORCH_POLL_S seconds (env ORCH_WATCH_FILE; an explicit --pr overrides the env value)")
    ap.add_argument("--post", action="store_true", help="post the review (one-shot default: dry run, writes would-post.json only; watch default: post, ORCH_POST=0 for a dry run)")
    ap.add_argument("--quota", action="store_true", help="run the Claude quota poller (QUOTA_INTERVAL_S, QUOTA_TIMEOUT_S, QUOTA_PORT) instead of reviewing; needs no GitHub credentials")
    ap.add_argument("--keep-sandbox", action="store_true")
    ap.add_argument("--work-dir", default=_env("ORCH_WORK_DIR") or os.path.join(os.path.expanduser("~"), "orchestrator-work"))
    ap.add_argument("--image", default=_env("OPENSHELL_IMAGE"))
    ap.add_argument("--provider", default=_env("OPENSHELL_PROVIDER"))
    ap.add_argument("--policy", default=_env("OPENSHELL_POLICY"))
    ap.add_argument("--gateway", default=_env("OPENSHELL_GATEWAY"))
    ap.add_argument("--deadline-s", type=float, default=None)
    ap.add_argument("--max-out-bytes", type=int, default=None)
    a = ap.parse_args(argv)
    mode = _env("ORCH_DISCOVERY", "file").strip().lower() or "file"  # file: the worklist; search: GitHub search; both: search plus the worklist as explicit includes
    if not a.watch and not a.pr and mode != "search":  # the image bakes ORCH_WATCH_FILE in; a debug one-shot with --pr must still work
        a.watch = _env("ORCH_WATCH_FILE")
    token = os.environ.get("GITHUB_TOKEN", "")
    scanner = Scanner([token, _env("CLAUDE_CODE_OAUTH_TOKEN"), _env("ANTHROPIC_API_KEY")])
    log = Log(scanner, stream or sys.stdout)
    problems = []
    if a.quota:
        return _quota(a, log, deps, problems)
    deadline_s = _num("--deadline-s" if a.deadline_s is not None else "ORCH_DEADLINE_S", 7200.0, float, problems, 1, raw=a.deadline_s)
    max_out = _num("--max-out-bytes" if a.max_out_bytes is not None else "ORCH_MAX_OUT_BYTES", 50 * 1024 * 1024, int, problems, 1, raw=a.max_out_bytes)
    context_max = _num("ORCH_CONTEXT_MAX_BYTES", 1024 ** 3, int, problems, 0)
    recipe_poll_s = _num("ORCH_POLL_INTERVAL_S", 30.0, float, problems, 0.1)
    poll_s = _num("ORCH_POLL_S", 60.0, float, problems, 1)
    max_parallel = _num("ORCH_MAX_PARALLEL", 2, int, problems, 1, 64)
    health_port = _num("ORCH_HEALTH_PORT", 8080, int, problems, 0, 65535)
    grace_s = _num("ORCH_GRACE_S", 25.0, float, problems, 0)
    expires_at = None
    if _env("ORCH_GITHUB_TOKEN_EXPIRES_AT").strip():
        try:
            expires_at = parse_config_expiry(_env("ORCH_GITHUB_TOKEN_EXPIRES_AT"))
        except (ValueError, OverflowError, OSError):
            problems.append("ORCH_GITHUB_TOKEN_EXPIRES_AT (not an ISO date or RFC3339 timestamp)")
    search_s = _num("ORCH_SEARCH_INTERVAL_S", 120.0, float, problems, 10)
    reviewer = _env("ORCH_REVIEW_REQUESTED_LOGIN").strip()
    authors = parse_logins(_env("ORCH_AUTHOR_LOGINS"), "ORCH_AUTHOR_LOGINS", problems)
    permits = parse_logins(_env("ORCH_PERMIT_LOGINS") or (reviewer if owner_ok(reviewer) else ""), "ORCH_PERMIT_LOGINS", problems)  # default: the owner who is asked to review
    if mode not in ("file", "search", "both"):
        problems.append("ORCH_DISCOVERY (file, search or both)")
        mode = "file"
    if reviewer and not owner_ok(reviewer):
        problems.append("ORCH_REVIEW_REQUESTED_LOGIN (not a GitHub login)")
    searching = mode != "file" and not a.pr  # --pr stays a one-shot whatever the mode
    watching = bool(a.watch) or searching  # `both` without a file is search only
    if mode == "search":
        a.watch = ""  # search mode ignores the file (ORCH_WATCH_FILE is baked into the image)
    # Selection rule: GITHUB_APP_ID set = GitHub App (installation tokens; GITHUB_TOKEN is then ignored); else the static PAT in GITHUB_TOKEN.
    app_id, key_file = _env("GITHUB_APP_ID").strip(), _env("GITHUB_APP_PRIVATE_KEY_FILE").strip()
    tokens = None
    if app_id or key_file or _env("GITHUB_APP_INSTALLATION_ID").strip():
        if not (app_id and key_file):
            problems.append("GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY_FILE (both are needed for a GitHub App)")
        elif not Path(key_file).is_file():
            problems.append("GITHUB_APP_PRIVATE_KEY_FILE (not a file)")
        else:
            tokens = AppTokens(app_id, key_file, _env("GITHUB_APP_INSTALLATION_ID").strip(), scanner=scanner)
    problems += [n for n, v in (("GITHUB_TOKEN (or the GITHUB_APP_* settings)", token or tokens), ("--image/OPENSHELL_IMAGE", a.image), ("--provider/OPENSHELL_PROVIDER", a.provider),
                                ("--policy/OPENSHELL_POLICY", a.policy)) if not v]
    if a.watch and a.pr:
        problems.append("--pr and --watch together")
    elif watching:
        pass
    else:
        try:
            parse_pr_url(a.pr)
        except ValueError as e:
            problems.append(f"--pr or --watch ({e})")
    owners = tuple(o.strip() for o in _env("ORCH_ALLOWED_OWNERS").split(",") if o.strip()) or DEFAULT_OWNERS
    if searching:
        problems += [f"ORCH_ALLOWED_OWNERS (not a GitHub owner name: {o[:40]!r})" for o in owners if not owner_ok(o)]
    orphan_cr = _env("ORCH_ORPHAN_CR_REAP", "dry-run").strip().lower()
    if orphan_cr not in ("off", "dry-run", "on"):
        problems.append("ORCH_ORPHAN_CR_REAP (off, dry-run or on)")
    prom = _env("ORCH_PROMETHEUS_URL").strip()
    if prom and not prom.lower().startswith(("http://", "https://")):
        problems.append("ORCH_PROMETHEUS_URL (not an http(s) URL)")
    if problems:
        log.error("configuration incomplete", missing=problems)
        return 2
    post = (a.post or _flag("ORCH_POST", True)) if watching else a.post
    cfg = Config(token, Path(a.work_dir), a.image, a.provider, a.policy, a.gateway, deadline_s, max_out,
                 recipe_poll_s, a.keep_sandbox, post, _env("REVIEWS_PLUGIN_DIR", "/opt/jewzaam-reviews"), _env("ORCH_REVIEWER_LOGIN"))
    cfg.tokens = tokens
    cfg.cleanup = watching
    cfg.allowed_owners = owners
    cfg.context_max_bytes = context_max
    cfg.review_request_login = reviewer
    cfg.token_expires_at = expires_at
    cfg.orphan_cr = orphan_cr
    cfg.prometheus_url = prom
    if watching:  # the Deployment owns the `rw-` names: its reaper never touches a one-shot or by-hand (`ra-`) sandbox
        cfg.sandbox_prefix = WATCH_PREFIX
    if deps is None:
        runner = Runner()
        identity = AppIdentity(tokens.login, cfg.reviewer_login) if tokens else None  # the one identity: gh.me and run.py read it
        gh = GitHub(token, tokens=tokens, identity=identity)
        deps = Deps(runner, gh, Poster(runner, scanner, cfg.plugin_dir, on_behalf_of=((lambda: ON_BEHALF_OF) if identity else None)), scanner,
                    kube=Kube.in_cluster(os.environ.get("OPENSHELL_WORKSPACE") or "openshell-sandboxes") if watching else None)
    if watching:
        disc = Discovery(deps.github, owners, authors, search_s, log=log,
                         app_mode=tokens is not None, permits=permits) if searching else None
        return _watch(cfg, deps, log, a.watch, owners, poll_s, max_parallel, grace_s, health_port, disc)
    out = run_review(cfg, deps, a.pr, log)
    log.info("result", ok=out.ok, step=out.step or None, reason=out.reason or None, posted=out.posted,
             would_post=out.would_post or None, findings=sum(out.counts.values()) if out.ok else None)
    if out.ok:
        print(scanner.line(f"ok: {sum(out.counts.values())} finding(s) {out.counts}; " + ("posted" if out.posted else f"dry run, payload in {out.would_post}")), file=sys.stderr)
    else:
        print(f"failed: step={out.step} reason={out.reason}", file=sys.stderr)
    return 0 if out.ok else 1


def _watch(cfg, deps, log, path, owners, poll_s, max_parallel, grace_s, health_port, discovery=None) -> int:
    w = Watcher(cfg, deps, log, path, owners, poll_s, max_parallel, grace_s, discovery=discovery)
    if health_port:
        try:
            serve_health(w, health_port)
        except OSError as e:  # the probe would kill the pod anyway; say why
            log.error("health endpoint not started", port=health_port, detail=type(e).__name__)
            return 2
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: w.stop.set())
    return w.run_forever()


def _quota(a, log, deps, problems) -> int:
    interval = _num("QUOTA_INTERVAL_S", 600.0, float, problems, 10)
    timeout = _num("QUOTA_TIMEOUT_S", 90.0, float, problems, 10)
    port = _num("QUOTA_PORT", 8080, int, problems, 1, 65535)
    problems += [n for n, v in (("--image/OPENSHELL_IMAGE", a.image), ("--provider/OPENSHELL_PROVIDER", a.provider), ("--policy/OPENSHELL_POLICY", a.policy)) if not v]
    if problems:
        log.error("configuration incomplete", missing=problems)
        return 2
    p = quota.Poller(deps.runner if deps else Runner(), log, log.scanner, a.image, a.provider, a.policy, a.gateway, interval, timeout, tracker=Tracker(Metrics()))
    try:
        quota.serve(p, port)
    except OSError as e:
        log.error("quota endpoint not started", port=port, detail=type(e).__name__)
        return 2
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: p.stop.set())
    return p.run_forever()
