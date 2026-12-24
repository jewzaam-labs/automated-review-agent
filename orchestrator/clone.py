"""Clone the PR head with the token only in the child's environment, prove none of it landed on disk, strip agent config."""
import base64
import os
import re
import shutil
import stat
from pathlib import Path

from .errors import StepError
from .proc import clean_env
from .scan import tail_lines

# ONE list of names: sandbox/recipe.sh and tools/git-lib.ps1 strip the same; tests/test_orch_scrub.py checks all three agree.
AGENT_CONFIG_NAMES = (".claude", "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json", ".claude.json", ".agents",
                      ".codex", ".codex-plugin", ".cursor", "copilot-instructions.md")
SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
URL_CREDS = re.compile(r"://[^/\s@]+@")
MAX_SCAN_BYTES = 2_000_000
BODY_CAP = 20000


def git_env(token: str) -> dict:
    """Credential via GIT_CONFIG_* in memory: never in a URL, argv or .git/config. Scoped to github.com so a redirect cannot carry it away."""
    header = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return clean_env({"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_CONFIG_NOSYSTEM": "1",
                      "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_COUNT": "1",
                      "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader", "GIT_CONFIG_VALUE_0": header})


def _git(runner, log, argv, repo_dir, env, timeout, scanner, what, deadline=None):
    r = runner.run(["git", *argv], cwd=repo_dir, env=env, timeout=deadline.cap(timeout) if deadline else timeout)
    if r.timed_out and deadline and deadline.expired():
        raise StepError("deadline", "deadline_exceeded", f"git {what} cut off by the overall deadline")
    if r.rc != 0:
        raise StepError("clone", "clone_failed", f"git {what} failed" + (" (timed out)" if r.timed_out else f" (exit {r.rc})"),
                        tail_lines(r.stderr or r.stdout, scanner))
    return r.stdout.strip()


def check_no_credentials(git_dir: Path, token: str, scanner) -> None:
    """No file under .git (objects/ aside: compressed) holds the token, an extraheader or a url with credentials."""
    for root, dirs, files in os.walk(git_dir):
        if Path(root) == git_dir and "objects" in dirs:
            dirs.remove("objects")
        for name in files:
            p = Path(root) / name
            try:
                if p.is_symlink() or p.stat().st_size > MAX_SCAN_BYTES:
                    continue
                text = p.read_bytes().decode("utf-8", "replace")
            except OSError as e:
                raise StepError("clone", "credential_in_tree", f"cannot read {p.relative_to(git_dir).as_posix()}: {type(e).__name__}")
            if token in text or "extraheader" in text.lower() or URL_CREDS.search(text) or scanner.hit(text) in ("secret value", "secret base64"):
                raise StepError("clone", "credential_in_tree", f"credential found in .git/{p.relative_to(git_dir).as_posix()}")


def write_pr_context(repo_dir: Path, meta) -> None:
    title = " ".join(meta.title.split())
    body = meta.body.encode("utf-8")[:BODY_CAP].decode("utf-8", "ignore")
    target = repo_dir / "pr-context.md"
    # The PR tree is untrusted: a symlink (or directory) of this name would redirect the write to any path on this host. Remove, then write.
    if os.path.lexists(target):
        try:
            _rm(str(target))
        except OSError as e:
            raise StepError("clone", "clone_failed", f"cannot replace pr-context.md: {type(e).__name__}")
    target.write_bytes(f"# {title}\n\n**Base:** {meta.base_ref}\n\n{body}\n".encode("utf-8"))  # bytes: no CRLF on Windows
    if target.is_symlink() or not target.is_file():
        raise StepError("clone", "clone_failed", "pr-context.md is not a regular file after writing")


def clone(runner, log, scanner, meta, token: str, stage: Path, deadline=None) -> Path:
    """Returns <stage>/<repo>: the directory name is the upload target's name."""
    if meta.state != "open":
        raise StepError("clone", "clone_failed", f"pull request is {meta.state}, not open")
    if not SAFE_REF.match(meta.base_ref) or ".." in meta.base_ref:
        raise StepError("clone", "clone_failed", "base ref has an unsafe name")
    repo_dir = stage / meta.repo
    repo_dir.mkdir(parents=True)
    env = git_env(token)
    url = f"https://github.com/{meta.owner}/{meta.repo}.git"
    g = lambda what, argv, t=300: _git(runner, log, argv, repo_dir, env, t, scanner, what, deadline)  # noqa: E731
    g("init", ["init", "-q"], 60)
    g("remote add", ["remote", "add", "origin", url], 60)
    g("fetch base", ["fetch", "-q", "--no-tags", "origin", f"+refs/heads/{meta.base_ref}:refs/remotes/origin/{meta.base_ref}"])
    # the review plugin asks git for the default branch (refs/remotes/origin/HEAD), which only a real `git clone` sets: point it at the base
    g("origin head", ["symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{meta.base_ref}"], 30)
    g("fetch pull head", ["fetch", "-q", "--no-tags", "origin", f"pull/{meta.number}/head"])
    g("checkout", ["checkout", "-q", "--detach", "FETCH_HEAD"], 120)
    head = g("rev-parse", ["rev-parse", "HEAD"], 30)
    if head != meta.head_sha:
        raise StepError("clone", "clone_failed", f"checked out {head[:7]} but the API says the head is {meta.head_sha[:7]}")
    check_no_credentials(repo_dir / ".git", token, scanner)
    g("set-url", ["remote", "set-url", "origin", url], 60)
    check_no_credentials(repo_dir / ".git", token, scanner)
    write_pr_context(repo_dir, meta)
    log.info("cloned", files=sum(1 for _ in repo_dir.iterdir()))
    return repo_dir


def _rm(path: str) -> None:
    if os.path.islink(path) or os.path.isfile(path):
        try:
            os.unlink(path)
        except PermissionError:
            os.chmod(path, stat.S_IWRITE)
            os.unlink(path)
    else:
        shutil.rmtree(path, onerror=lambda f, p, e: (os.chmod(p, stat.S_IWRITE), f(p)))


def _hits(root: Path) -> list:
    found = []
    for cur, dirs, files in os.walk(root):  # followlinks False: a symlinked .claude is unlinked, never entered
        if Path(cur) == root and ".git" in dirs:
            dirs.remove(".git")
        dirs[:] = [d for d in dirs if d != ".git"]
        found += [os.path.join(cur, n) for n in dirs + files if n in AGENT_CONFIG_NAMES]
    return found


def strip_agent_config(root: Path) -> int:
    """Remove every agent-config name at any depth, .git pruned. Fails closed: anything left means no review."""
    cur = "(listing the tree)"
    try:
        n = 0
        for p in _hits(root):
            cur = os.path.relpath(p, root).replace(os.sep, "/")
            if os.path.lexists(p):
                _rm(p)
                n += 1
        cur = "(listing the tree)"
        left = _hits(root)
    except OSError as e:
        raise StepError("strip", "agent_config_strip_failed", f"could not remove agent config {cur[:120]}: {type(e).__name__}")
    if left:
        raise StepError("strip", "agent_config_strip_failed", f"agent config still present after removal: {os.path.relpath(left[0], root)[:120]}")
    return n
