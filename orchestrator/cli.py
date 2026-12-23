import argparse
import os
import sys
from pathlib import Path

from .github import GitHub, parse_pr_url
from .logs import Log
from .post import Poster
from .proc import Runner
from .run import Config, Deps, run_review
from .scan import Scanner


def _env(name, default=""):
    return os.environ.get(name, default)


def main(argv=None, deps=None, stream=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m orchestrator", description="Review one pull request in an OpenShell sandbox.")
    ap.add_argument("--pr", required=True, help="https://github.com/<owner>/<repo>/pull/<n>")
    ap.add_argument("--post", action="store_true", help="post the review (default: dry run, writes would-post.json only)")
    ap.add_argument("--keep-sandbox", action="store_true")
    ap.add_argument("--work-dir", default=_env("ORCH_WORK_DIR") or os.path.join(os.path.expanduser("~"), "orchestrator-work"))
    ap.add_argument("--image", default=_env("OPENSHELL_IMAGE"))
    ap.add_argument("--provider", default=_env("OPENSHELL_PROVIDER"))
    ap.add_argument("--policy", default=_env("OPENSHELL_POLICY"))
    ap.add_argument("--gateway", default=_env("OPENSHELL_GATEWAY"))
    ap.add_argument("--deadline-s", type=float, default=float(_env("ORCH_DEADLINE_S", "7200")))
    ap.add_argument("--max-out-bytes", type=int, default=int(_env("ORCH_MAX_OUT_BYTES", str(50 * 1024 * 1024))))
    a = ap.parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN", "")
    scanner = Scanner([token, _env("CLAUDE_CODE_OAUTH_TOKEN"), _env("ANTHROPIC_API_KEY")])
    log = Log(scanner, stream or sys.stdout)
    problems = [n for n, v in (("GITHUB_TOKEN", token), ("--image/OPENSHELL_IMAGE", a.image), ("--provider/OPENSHELL_PROVIDER", a.provider),
                               ("--policy/OPENSHELL_POLICY", a.policy)) if not v]
    try:
        parse_pr_url(a.pr)
    except ValueError as e:
        problems.append(f"--pr ({e})")
    if problems:
        log.error("configuration incomplete", missing=problems)
        return 2
    cfg = Config(token, Path(a.work_dir), a.image, a.provider, a.policy, a.gateway, a.deadline_s, a.max_out_bytes,
                 float(_env("ORCH_POLL_INTERVAL_S", "30")), a.keep_sandbox, a.post, _env("REVIEWS_PLUGIN_DIR", "/opt/jewzaam-reviews"))
    if deps is None:
        runner = Runner()
        deps = Deps(runner, GitHub(token), Poster(runner, scanner, cfg.plugin_dir), scanner)
    out = run_review(cfg, deps, a.pr, log)
    log.info("result", ok=out.ok, step=out.step or None, reason=out.reason or None, posted=out.posted,
             would_post=out.would_post or None, findings=sum(out.counts.values()) if out.ok else None)
    if out.ok:
        print(scanner.line(f"ok: {sum(out.counts.values())} finding(s) {out.counts}; " + ("posted" if out.posted else f"dry run, payload in {out.would_post}")), file=sys.stderr)
    else:
        print(f"failed: step={out.step} reason={out.reason}", file=sys.stderr)
    return 0 if out.ok else 1
