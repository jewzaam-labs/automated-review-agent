"""Related repositories: the code the PR's repo depends on, found in the PR head tree and cloned (shallow, read-only context) for the review.

Discovery is by file, never by a configured list: workflow `uses:`, `git+https://github.com/...` pins, `ghcr.io/...` images in YAML and Dockerfile `FROM`
(an image is mapped to its source repo by the OCI label `org.opencontainers.image.source`, never by its name). Depth 1: a related repo's own
dependencies are not followed. Anything unreadable is skipped and logged; it never fails the review.
"""
import json
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import clone as clone_mod
from .errors import StepError

CASES = ("workflow", "pip", "image", "dockerfile")
MAX_FILE = 1_000_000
OWNER = r"[A-Za-z0-9][A-Za-z0-9-]*"
USES = re.compile(rf"^\s*(?:-\s*)?uses:\s*[\"']?({OWNER})/([A-Za-z0-9._-]+)(?:/[^@\s\"']*)?@([^\s\"'#]+)", re.M)
GITPLUS = re.compile(rf"git\+https://github\.com/({OWNER})/([A-Za-z0-9._-]+)(?:@([^\s\"'#;,\])]+))?")
GHCR = re.compile(r"ghcr\.io/([a-z0-9][a-z0-9-]*)/([a-z0-9][a-z0-9._/-]*)(?::([A-Za-z0-9_][A-Za-z0-9_.-]*))?(?:@(sha256:[0-9a-f]{64}))?")
FROM = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)", re.I | re.M)
SOURCE_URL = re.compile(r"^https://github\.com/([A-Za-z0-9][A-Za-z0-9-]*)/([A-Za-z0-9._-]+?)(?:\.git)?/?$")
SHA = re.compile(r"^[0-9a-f]{40}$")
DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
MANIFESTS = ", ".join(("application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                       "application/vnd.docker.distribution.manifest.list.v2+json", "application/vnd.docker.distribution.manifest.v2+json"))


class Unresolved(Exception):
    """An image that cannot be mapped to a source repo; .args[0] is the skip reason."""


# ---- discovery ------------------------------------------------------------------------------------------------------------------------------------

def _files(root: Path, log=None):
    """(posix relative path, text) of every candidate file. .git pruned; a submodule directory (it holds a `.git` file) is not part of the PR repo's own tree."""
    for cur, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        if Path(cur) != root and ".git" in files:
            dirs[:] = []
            continue
        for n in sorted(files):
            p = Path(cur) / n
            low = n.lower()
            if not (low.endswith((".yml", ".yaml", ".txt", ".toml")) or low.startswith(("containerfile", "dockerfile"))):
                continue
            try:
                if p.is_symlink() or p.stat().st_size > MAX_FILE:
                    continue
                yield p.relative_to(root).as_posix(), p.read_text(encoding="utf-8", errors="replace")
            except OSError as e:
                if log:
                    log.warning("related candidate file unreadable", path=p.relative_to(root).as_posix(), error=type(e).__name__)


def _image(m):
    return m.group(1), m.group(2).rstrip("./-"), m.group(4) or m.group(3) or "latest"


def candidates(root: Path, log=None):
    """[(case, owner, repo_or_image, ref_or_tag)] in a fixed order (workflows, pip, images, Dockerfiles), files sorted: the first ref of a repo wins."""
    out = {c: [] for c in CASES}
    for rel, text in _files(root, log):
        base = rel.rsplit("/", 1)[-1].lower()
        if rel.startswith(".github/workflows/") and base.endswith((".yml", ".yaml")):
            out["workflow"] += [(o, r, ref) for o, r, ref in USES.findall(text)]
        if base == "pyproject.toml" or (base.startswith("requirements") and base.endswith(".txt")):
            for o, r, ref in GITPLUS.findall(text):
                out["pip"].append((o, r[:-4] if r.endswith(".git") else r, ref))
        if base.endswith((".yml", ".yaml")):
            for line in text.splitlines():
                if not line.lstrip().startswith("#"):
                    out["image"] += [_image(m) for m in GHCR.finditer(line)]
        if base.startswith(("containerfile", "dockerfile")):
            for m in FROM.finditer(text):
                g = GHCR.match(m.group(1))
                if g:
                    out["dockerfile"].append(_image(g))
    return [(c, *t) for c in CASES for t in out[c]]


def discover(root: Path, self_slug: str, owners, resolve, log=None):
    """({"owner/repo": (ref, case)}, {case: n}, {reason: n}). `resolve(owner, image, tag) -> (source "owner/repo", revision or "")`, raising Unresolved(reason)."""
    allowed = {o.lower() for o in owners}
    found, by_case, skipped, conflicts = {}, {}, {}, []
    seen_img = {}

    def skip(why):
        skipped[why] = skipped.get(why, 0) + 1

    for case, o, name, ref in candidates(root, log):
        if o.lower() not in allowed:
            skip("owner")
            continue
        if case in ("image", "dockerfile"):
            key = (o, name, ref)
            if key not in seen_img:
                try:
                    seen_img[key] = resolve(o, name, ref)
                except Unresolved as e:
                    seen_img[key] = e.args[0]
            got = seen_img[key]
            if isinstance(got, str):
                skip(got)
                continue
            slug, ref = got
            o = slug.split("/")[0]
            if o.lower() not in allowed:
                skip("owner")
                continue
        else:
            slug = f"{o}/{name}"
        if slug.split("/")[1].startswith("."):  # "." and ".." would make the clone directory the context root or its parent
            if log:
                log.warning("related candidate skipped", repo=slug, reason="bad_name")
            skip("bad_name")
            continue
        ref = ref if ref and clone_mod.SAFE_REF.match(ref) and ".." not in ref else ""
        if slug.lower() == self_slug.lower():
            skip("self")
        elif slug.lower() in {k.lower() for k in found}:
            skip("duplicate")
            first = next(v for k, v in found.items() if k.lower() == slug.lower())[0]
            if ref != first:
                conflicts.append(slug)
        else:
            found[slug] = (ref, case)
            by_case[case] = by_case.get(case, 0) + 1
    return found, by_case, skipped, conflicts


# ---- OCI label lookup ----------------------------------------------------------------------------------------------------------------------------

def ghcr_http(url, headers, timeout=30):
    """(status, body). Redirects (blob downloads go to a CDN) are followed by hand, without the Authorization header."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    for _ in range(4):
        try:
            with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                return r.status, r.read(2_000_000)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location")
            if e.code in (301, 302, 303, 307, 308) and loc:
                url = urllib.parse.urljoin(url, loc)
                headers = {k: v for k, v in headers.items() if k.lower() != "authorization"}
                continue
            return e.code, b""
    return 0, b""


def oci_source(owner: str, image: str, tag: str, http=ghcr_http, log=None):
    """(source "owner/repo", revision) from the image's OCI labels (anonymous pull token; an index is resolved to its first linux/amd64 manifest)."""
    name = f"{owner}/{image}"

    def get_json(url, headers):
        why, status = "image_unavailable", None  # reason values stay bounded: they may become counter labels
        try:
            status, body = http(url, headers)
            doc = json.loads(body) if status == 200 else None
            if status != 200:
                why = f"image_http_{status}"
        except OSError:
            doc, why = None, "image_network"
        except ValueError:
            doc = None
        if not isinstance(doc, dict):
            fail(why, status)
        return doc

    def fail(why, status=None):  # every Unresolved is logged once here, with the image and the reason
        if log:
            log.warning("related image lookup failed", image=f"{name}:{tag}", reason=why, status=status)
        raise Unresolved(why)

    tok = get_json(f"https://ghcr.io/token?scope=repository:{urllib.parse.quote(name, safe='')}:pull", {}).get("token")
    if not isinstance(tok, str) or not tok:
        fail("image_unavailable", 200)
    hdr = {"Authorization": "Bearer " + tok, "Accept": MANIFESTS}
    base = f"https://ghcr.io/v2/{name}"
    m = get_json(f"{base}/manifests/{tag}", hdr)
    notes = dict(m.get("annotations") or {})
    if isinstance(m.get("manifests"), list):
        pick = next((x for x in m["manifests"] if isinstance(x, dict) and (x.get("platform") or {}).get("os") == "linux"
                     and (x.get("platform") or {}).get("architecture") == "amd64" and DIGEST.match(str(x.get("digest")))), None)
        if not pick:
            fail("image_unavailable", 200)
        m = get_json(f"{base}/manifests/{pick['digest']}", hdr)
        notes = {**notes, **(m.get("annotations") or {})}
    digest = str((m.get("config") or {}).get("digest"))
    if not DIGEST.match(digest):
        fail("image_unavailable", 200)
    labels = (get_json(f"{base}/blobs/{digest}", hdr).get("config") or {}).get("Labels") or {}
    src = labels.get("org.opencontainers.image.source") or notes.get("org.opencontainers.image.source")
    if not src:
        fail("no_label", 200)
    g = SOURCE_URL.match(str(src).strip())
    if not g:
        fail("label_not_github", 200)
    rev = str(labels.get("org.opencontainers.image.revision") or notes.get("org.opencontainers.image.revision") or "")
    return f"{g.group(1)}/{g.group(2)}", rev if SHA.match(rev) else ""


# ---- clone ----------------------------------------------------------------------------------------------------------------------------------------

def _tree_bytes(root: Path) -> int:
    return sum(os.lstat(os.path.join(c, f)).st_size for c, _, fs in os.walk(root) for f in fs)


def _fetch(runner, log, scanner, slug, ref, token, dest: Path, deadline):
    o, r = slug.split("/")
    env = clone_mod.git_env(token)
    g = lambda what, argv, t=300: clone_mod._git(runner, log, argv, dest, env, t, scanner, what, deadline)  # noqa: E731
    g("init", ["init", "-q"], 60)
    g("remote add", ["remote", "add", "origin", f"https://github.com/{o}/{r}.git"], 60)
    try:
        g("fetch", ["fetch", "-q", "--no-tags", "--depth", "1", "origin", ref or "HEAD"])
    except StepError as e:
        if e.step == "deadline" or not ref:
            raise
        log.warning("related ref not fetchable, using the default branch", repo=slug, ref=ref)
        g("fetch", ["fetch", "-q", "--no-tags", "--depth", "1", "origin", "HEAD"])
    g("checkout", ["checkout", "-q", "--detach", "FETCH_HEAD"], 120)
    clone_mod.check_no_credentials(dest / ".git", token, scanner)
    clone_mod._rm(str(dest / ".git"))  # context only: no history, no git state in the sandbox
    for cur, dirs, files in os.walk(dest):  # a link would make the upload read a host file
        for n in dirs + files:
            if os.path.islink(os.path.join(cur, n)):
                os.unlink(os.path.join(cur, n))


def make_admit(info, self_slug: str, log=None):
    """admit(owner, repo) -> (reason, bytes). `info(owner, repo)` is GET /repos/{owner}/{repo} with that owner's token (raises StepError/OSError).
    reason "" = admitted; "unreadable" = the lookup failed; "private" = a private repo is admitted only into a private PR repo of the same owner.
    bytes = the API `size` (KB) * 1024, an estimate. A failed lookup of the PR repo itself counts as public (fail closed)."""
    cache = {}

    def meta(o, r):
        k = f"{o}/{r}".lower()
        if k not in cache:
            try:
                d = info(o, r)
                cache[k] = (d["private"], int(d.get("size") or 0) * 1024) if isinstance(d.get("private"), bool) else None
            except (StepError, OSError, ValueError, TypeError, KeyError, AttributeError) as e:
                cache[k] = None
                m = re.search(r"answered (\d{3})", e.detail) if isinstance(e, StepError) else None  # github.get puts the status in the detail
                if log:
                    log.warning("related repo lookup failed", repo=k, error=type(e).__name__, status=int(m.group(1)) if m else None)
        return cache[k]

    def admit(o, r):
        got = meta(o, r)
        if got is None:
            return "unreadable", 0
        if got[0]:
            so, sr = self_slug.split("/")
            me = meta(so, sr)
            if not (me and me[0] and o.lower() == so.lower()):
                return "private", 0
        return "", got[1]
    return admit


def build_context(runner, log, scanner, token_for, owners, repo_dir: Path, self_slug: str, ctx_root: Path, deadline, max_bytes: int, admit, http=ghcr_http) -> list:
    """Clone every related repo to <ctx_root>/<owner>/<repo>; returns the slugs. Logs one `related` line. The caller strips agent config over ctx_root (fail closed).
    admit: see make_admit. The API size skips a repo before it is fetched; the size of the cloned tree is the backstop."""
    found, by_case, skipped, conflicts = discover(repo_dir, self_slug, owners, lambda o, i, t: oci_source(o, i, t, http, log), log)
    done, used = [], 0
    for slug, (ref, case) in found.items():
        o, r = slug.split("/")
        dest = ctx_root / o / r
        why, est = admit(o, r)
        if why == "private":  # "unreadable" was logged by make_admit
            log.warning("related repo not fetched", repo=slug, reason="private")
        if not why and used + est > max_bytes:
            why = "too_large"
            log.warning("related repo not fetched", repo=slug, reason="too_large", estimate_bytes=est, used_bytes=used, max_bytes=max_bytes)
        made = False
        if not why:
            try:
                dest.mkdir(parents=True)
                made = True
                _fetch(runner, log, scanner, slug, ref, token_for(o, r), dest, deadline)
                size = _tree_bytes(dest)
                if used + size > max_bytes:
                    why = "too_large"
                    log.warning("related repo not fetched", repo=slug, reason="too_large", size_bytes=size, used_bytes=used, max_bytes=max_bytes)
            except (StepError, OSError) as e:
                if isinstance(e, StepError) and e.step == "deadline":
                    raise
                why = "unreadable"
                if isinstance(e, StepError):
                    log.warning("related repo not fetched", repo=slug, step=e.step, reason=e.reason, detail=e.detail, tail=e.tail or None)
                else:
                    log.warning("related repo not fetched", repo=slug, error=type(e).__name__, detail=str(e))
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            by_case[case] -= 1
            if made:
                shutil.rmtree(dest, ignore_errors=True)
            continue
        used += size
        done.append(slug)
    log.info("related", repos=done, count=len(done), by_case=json.dumps(by_case), skipped=json.dumps(skipped), conflicts=conflicts or None, bytes=used)
    return done
