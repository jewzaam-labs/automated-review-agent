# Apply the adjudication verdicts mechanically (ported unchanged from jewzaam/openshell-sandbox scripts/pr-autoreview-recipes/jewzaam-review.sh).
# args: clone rendered-findings-json base adjudication-json rerender-cli.py|- report-json
import json, subprocess, sys
from pathlib import Path

clone, rendered, base, adj_path, rerender, report_path = sys.argv[1:7]
clone, rendered = Path(clone), Path(rendered)
# rerender: the jewzaam-reviews orchestrator, whose stage files are the source
# of the rendered findings; "-" for findings with no stage directory, edited
# in place (post-review.py posts the findings in the json, taking each one's
# text from the .md by id, so dropping a finding from the json drops its post).
staged = rerender != "-"
stage = clone / ".tmp-review" / "20-findings"

doc = json.loads(rendered.read_text(encoding="utf-8-sig"))
findings = {f["content_hash"]: f for f in doc["findings"]}
graded = {h for h, f in findings.items() if f.get("severity") in ("critical", "important")}


def load_model_json(path):
    """The verdict file is written by a model, which may leave text after the JSON (a second line, a note). Take the first document, report the rest; a file with no JSON still fails."""
    text = Path(path).read_text(encoding="utf-8-sig")
    obj, end = json.JSONDecoder().raw_decode(text.lstrip())
    rest = text.lstrip()[end:].strip()
    if rest:
        print(f"WARNING {path}: ignored {len(rest)} chars after the JSON document: {rest[:200]!r}")
    return obj


verdicts = load_model_json(adj_path).get("verdicts") or []
removes = {v.get("content_hash"): v for v in verdicts if v.get("verdict") == "remove"}


def quote_lines(quote):
    return [ln.strip() for ln in str(quote or "").splitlines() if ln.strip()]


def head_range(path, rng):
    lines = (clone / path).read_text(encoding="utf-8", errors="replace").splitlines()
    start, _, end = str(rng).partition("-")
    return lines[int(start) - 1:int(end or start)]


def _rel(path):
    """A cited path, relative to the clone (a skill may cite it absolute)."""
    if path and Path(path).is_absolute():
        try:
            return str(Path(path).relative_to(clone))
        except ValueError:
            return path
    return path


def check(h, v):
    """None when the removal's evidence holds, else why not."""
    if h not in findings:
        return "not a finding in the rendered file"
    reason = str(v.get("reason") or "").strip()
    if reason.startswith("duplicate of "):
        canon = reason.split()[2].strip(".,;:\"'") if len(reason.split()) > 2 else ""
        if canon not in findings or canon == h:
            return f"duplicate of {canon or '?'}, which is not another finding"
        if canon in removes:
            return f"duplicate of {canon}, which is itself removed"
        return None
    ev = v.get("base_evidence") or {}
    path, wanted = _rel(ev.get("path")), quote_lines(ev.get("quote"))
    if not path or not wanted:
        return "no base_evidence quote"
    cited = [loc for loc in findings[h]["locations"] if _rel(loc.get("path")) == path]
    if not cited:
        return f"evidence path {path} is not one of the finding's cited paths"
    try:
        at_head = [ln.strip() for loc in cited for ln in head_range(path, loc.get("line"))]
    except (OSError, ValueError) as exc:
        return f"cannot read the cited range at HEAD: {exc}"
    shown = subprocess.run(["git", "-C", str(clone), "show", f"{base}:{path}"],
                           capture_output=True, text=True, timeout=60)
    if shown.returncode != 0:
        return f"git show {base[:12]}:{path} failed: {shown.stderr.strip()}"
    at_base = {ln.strip() for ln in shown.stdout.splitlines()}
    for q in wanted:
        if not any(q in ln for ln in at_head):
            return f"quote not inside the cited location at HEAD: {q!r}"
        if not any(q in ln for ln in at_base):
            return f"quote not at the merge base: {q!r}"
    return None


applied, failed = [], []
envelope_path = stage / "_envelope.json"
envelope = json.loads(envelope_path.read_text(encoding="utf-8-sig")) if staged else doc
for h, v in removes.items():
    why = check(h, v)
    stage_file = stage / f"{h}.json"
    if why is None and staged and not stage_file.is_file():
        why = f"no stage file {stage_file}"
    if why:
        failed.append({"content_hash": h, "id": v.get("id"), "why": why})
        print(f"EVIDENCE FAILED {h}: {why} (finding kept)")
        continue
    f = findings[h]
    if staged:
        stage_file.unlink()
    envelope.setdefault("issues", []).append({
        "severity": "warning", "kind": "finding_removed", "source_component": "rewrite",
        "message": f"{f['id']} \"{f['title']}\" removed: {str(v.get('reason') or '').strip()}",
    })
    applied.append({"content_hash": h, "id": f["id"], "title": f["title"], "reason": v.get("reason")})
if staged:
    envelope_path.write_text(json.dumps(envelope, indent=2) + "\n", encoding="utf-8")
    subprocess.run([sys.executable, rerender, "--rerender"], cwd=clone, check=True, timeout=600)
else:
    removed = {a["content_hash"] for a in applied}
    doc["findings"] = [f for f in doc["findings"] if f["content_hash"] not in removed]
    tmp = rendered.with_name(rendered.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    tmp.replace(rendered)

after = {f["content_hash"] for f in json.loads(rendered.read_text(encoding="utf-8-sig"))["findings"]}
removed_hashes = {a["content_hash"] for a in applied}
problems = [f"{h} removed but still rendered" for h in removed_hashes & after]
problems += [f"{h} kept but missing after render" for h in (graded - removed_hashes) - after]
report = {"base": base, "removed": applied, "evidence_failed": failed,
          "not_adjudicated": sorted(graded - {v.get("content_hash") for v in verdicts}),
          "verify": problems or "PASS"}
Path(report_path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
print(f"removed {len(applied)}, evidence failed {len(failed)}, verify: {'PASS' if not problems else 'FAIL'}")
for p in problems:
    print(f"FAIL {p}", file=sys.stderr)
sys.exit(1 if problems else 0)
