"""The sandbox's output is untrusted input to the privileged side: vet the archive, extract only what is expected, parse against a shape."""
import io
import json
import posixpath
import re
import tarfile
from pathlib import Path, PurePosixPath

from .errors import StepError

MAX_FILE_BYTES = 10 * 1024 * 1024
SEVERITIES = ("critical", "important", "suggestion", "needs-review")
# match.json: the thread-matching step's answer (only present when earlier findings are open as threads); untrusted like the rest.
EXPECTED = re.compile(r"^(Findings-review[A-Za-z0-9._-]*\.(json|md)|03-apply\.json|match\.json|turns\.jsonl|costs\.json)$")


def _plain(name: str) -> str:
    """The member's relative name, or StepError: no absolute path, no '..', no drive or backslash tricks."""
    p = PurePosixPath(name)
    if name.startswith(("/", "\\")) or ":" in name or "\\" in name or ".." in p.parts:
        raise StepError("collect", "outputs_invalid", f"archive member has an unsafe name: {name[:80]!r}")
    return "/".join(x for x in p.parts if x != ".")


def extract(raw: bytes, dest: Path, cap: int) -> list:
    """Vet every member, then extract only the expected files (filter='data') into the fresh, empty dest."""
    if dest.exists() and any(dest.iterdir()):
        raise StepError("collect", "other", "extraction directory is not empty")
    dest.mkdir(parents=True, exist_ok=True)
    try:
        tar = tarfile.open(fileobj=io.BytesIO(raw), mode="r:")
        members = tar.getmembers()
    except (tarfile.TarError, EOFError, OSError):
        raise StepError("collect", "outputs_invalid", "output is not a readable tar archive")
    with tar:
        declared = 0
        for m in members:
            _plain(m.name)
            if not (m.isreg() or m.isdir()):
                raise StepError("collect", "outputs_invalid", f"archive member is not a plain file or directory: {m.name[:80]!r}")
            declared += m.size if m.isreg() else 0
        if declared > cap:
            raise StepError("collect", "outputs_over_cap", f"archive declares {declared} bytes, cap is {cap}")
        keep, seen = [], set()
        for m in members:
            n = _plain(m.name)
            if m.isreg() and EXPECTED.match(n) and n not in seen:
                if m.size > MAX_FILE_BYTES:
                    raise StepError("collect", "outputs_over_cap", f"{n} is {m.size} bytes, per-file cap is {MAX_FILE_BYTES}")
                m.name = n
                keep.append(m)
                seen.add(n)
        try:
            tar.extractall(dest, members=keep, filter="data")
        except (tarfile.TarError, OSError):
            raise StepError("collect", "outputs_invalid", "extraction refused a member")
    return sorted(seen)


def _load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise StepError("validate", "outputs_invalid", f"{path.name} is not valid JSON")


def count_severities(findings: Path) -> dict:
    counts = {}
    for i in _load(findings).get("findings", []):
        counts[i["severity"]] = counts.get(i["severity"], 0) + 1
    return counts


def drop_context(findings: Path, clone_dir: str) -> int:
    """Remove the findings whose every cited path is related code (/sandbox/context/...): that code is reference only, a finding must be about the PR's files.
    Paths are resolved against the checkout like the sandbox does. Returns how many were dropped."""
    doc = _load(findings)
    keep, dropped = [], 0
    for f in doc["findings"]:
        paths = [posixpath.normpath(posixpath.join(clone_dir, str(loc.get("path", "")))) for loc in (f.get("locations") or []) if isinstance(loc, dict)]
        if paths and all(p.startswith("/sandbox/context/") for p in paths):
            dropped += 1
        else:
            keep.append(f)
    if dropped:
        doc["findings"] = keep
        findings.write_text(json.dumps(doc, indent=2) + chr(10), encoding="utf-8")
    return dropped


def run_tag(findings: Path) -> str:
    """The plugin's visible `(run <run_id>)` header text for this findings file (post-review.py run_tag, all findings), or "" without a run_id."""
    rid = _load(findings).get("run_id")
    return f"(run {rid})" if rid else ""


def validate(out: Path, pr: int):
    """(findings json path, severity counts). Needs the findings json and its .md (the poster reads both) and 03-apply.json with verify PASS."""
    exact = out / f"Findings-review-pr-{pr}.json"
    cands = [exact] if exact.is_file() else sorted(p for p in out.glob("Findings-review*.json") if not re.search(r"supplementary|-intent", p.name))
    if not cands:
        raise StepError("validate", "outputs_missing", "no Findings-review*.json in the output")
    if len(cands) > 1:
        raise StepError("validate", "outputs_invalid", "more than one Findings-review*.json in the output")
    f = cands[0]
    if not f.with_suffix(".md").is_file():
        raise StepError("validate", "outputs_missing", f"{f.name} has no .md next to it")
    doc = _load(f)
    items = doc.get("findings") if isinstance(doc, dict) else None
    if not isinstance(items, list):
        raise StepError("validate", "outputs_invalid", "findings file has no findings list")
    counts = {}
    for i in items:
        if not (isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("title"), str) and i.get("severity") in SEVERITIES):
            raise StepError("validate", "outputs_invalid", "a finding lacks id, title or a known severity")
        counts[i["severity"]] = counts.get(i["severity"], 0) + 1
    ap = out / "03-apply.json"
    if not ap.is_file():
        raise StepError("validate", "outputs_missing", "no 03-apply.json in the output")
    a = _load(ap)
    if not (isinstance(a, dict) and a.get("verify") == "PASS"):
        raise StepError("validate", "outputs_invalid", "03-apply.json verify is not PASS")
    return f, counts


def local_fallbacks(findings: Path, limit: int = 5, width: int = 200) -> list:
    """Messages of the jewzaam-reviews `issues` that say a step ran on Claude although the local model backend is configured
    (selector, dedup). Untrusted sandbox text: only these entries, each cut to `width`, at most `limit`. [] when there are none or the file is unreadable."""
    try:
        doc = json.loads(findings.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    issues = doc.get("issues") if isinstance(doc, dict) else None
    msgs = [i["message"] for i in issues or [] if isinstance(i, dict) and isinstance(i.get("message"), str) and "local backend not used" in i["message"]]
    return [m[:width] for m in msgs[:limit]]
