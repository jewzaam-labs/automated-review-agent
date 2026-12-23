#!/usr/bin/env bash
# Phase 1 by-hand run: one real PR through the production image and recipe. Run from the WSL box that can reach the gateway.
# Prints PASS/FAIL/MEASURE lines only; command output goes to $OUT. The token is read from the environment and never printed.
#
#   export IMAGE=ghcr.io/<owner>/automated-review-agent-sandbox@sha256:<digest>   (from the sandbox-image job summary)
#   export REPO_URL=https://github.com/<owner>/<repo>.git PR=<number> BASE=<base branch, default main>
#   read -rs CLAUDE_CODE_OAUTH_TOKEN; export CLAUDE_CODE_OAUTH_TOKEN
#   bash sandbox/run-by-hand.sh
# Optional: KEEP=1 keeps the sandbox, provider and profile. The output directory is always kept.
# Needs the Phase 0 objects gone (spike/run.sh cleans its own); reuses spike/provider-profile.yaml and spike/policy.yaml.
set -euo pipefail

: "${IMAGE:?set IMAGE to the sandbox-image digest reference}"
: "${REPO_URL:?set REPO_URL to the repository clone URL}"
: "${PR:?set PR to the pull request number}"
: "${CLAUDE_CODE_OAUTH_TOKEN:?export CLAUDE_CODE_OAUTH_TOKEN in this shell (read -rs)}"
BASE="${BASE:-main}"
export OPENSHELL_WORKSPACE="${OPENSHELL_WORKSPACE:-openshell-sandboxes}"
NS="${NS:-openshell-sandboxes}"
GATEWAY="${GATEWAY:-k3s}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SPIKE="$HERE/../spike"
ID="ra-phase1-byhand"
SBX="$ID"; PROV="claude-oauth-$ID"; PROFILE="claude-code-oauth-spike"
# Under $HOME, not /tmp: a snap-packaged openshell CLI has its own private /tmp and cannot see the checkout it must upload ("local path does not exist"). Set RUN_DIR to move it.
mkdir -p "${RUN_DIR:-$HOME}"; OUT="$(mktemp -d "${RUN_DIR:-$HOME}/ra-byhand.XXXXXX")"; FAILS=0; PROFILE_CMD=(profile)

t() { local s=$1; shift; timeout --kill-after=5 "$s" "$@" </dev/null; }
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; FAILS=$((FAILS + 1)); }
measure() { echo "MEASURE $*"; }

# The token must not survive in any captured file, at any depth (the fetched out/ tree included). The checkout in work/ is the uploaded clone, not output:
# it is deleted instead of rewritten, since a rewrite would corrupt git objects.
redact_out() {
  [ -d "$OUT" ] || return 0
  rm -rf "$OUT/work"
  local f
  while IFS= read -r -d '' f; do
    awk 'BEGIN { t = ENVIRON["CLAUDE_CODE_OAUTH_TOKEN"] } { while ((i = index($0, t)) > 0) $0 = substr($0, 1, i - 1) "[REDACTED]" substr($0, i + length(t)); print }' "$f" > "$f.red" && mv "$f.red" "$f"
  done < <(find "$OUT" -type f -print0)
}
# del <label> cmd...: "not found" is fine; any other failure leaves an object (the provider holds the real token) and fails the run.
del() {
  local label=$1; shift
  if t 60 "$@" >"$OUT/cleanup.last" 2>&1; then return 0; fi
  grep -qi 'not found\|notfound' "$OUT/cleanup.last" && return 0
  fail "cleanup incomplete: $label remains (delete it by hand; the provider holds the real token)"
}
cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" = 1 ]; then redact_out; echo "KEEP=1: left $SBX, $PROV, $PROFILE; logs in $OUT"; return; fi
  del "sandbox $SBX" openshell sandbox delete "$SBX"
  del "provider $PROV" openshell provider delete "$PROV"
  del "profile $PROFILE" openshell "${PROFILE_CMD[@]}" delete "$PROFILE"
  redact_out
  # The findings are the product of this run: $OUT is always kept (the token is redacted from it).
  echo "logs and findings in $OUT"; [ "$FAILS" -eq 0 ] || [ "$rc" -ne 0 ] || exit 1
}

# 0. image is anonymously pullable (a private package shows up only as ConfigurationPending for 300 s)
case "$IMAGE" in
  ghcr.io/*@sha256:*)
    repo="${IMAGE#ghcr.io/}"; repo="${repo%@*}"; dig="${IMAGE#*@}"
    tok="$(t 20 curl -fsS "https://ghcr.io/token?scope=repository:${repo}:pull" 2>/dev/null | jq -r '.token // empty' || true)"
    code="$(t 30 curl -sS -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${tok}" \
      -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json' \
      "https://ghcr.io/v2/${repo}/manifests/${dig}" 2>/dev/null || true)"
    if [ "$code" = 200 ]; then pass "image is anonymously pullable"
    else fail "image not anonymously pullable (http ${code:-none}): make the GHCR package public, or the digest does not exist"; exit 1; fi ;;
  *) echo "SKIP image pull check (not a ghcr.io digest reference)" ;;
esac
t 30 openshell gateway select "$GATEWAY" >"$OUT/gateway.log" 2>&1 && pass "gateway $GATEWAY selected" || { fail "gateway $GATEWAY not selectable"; exit 1; }
if t 20 openshell profile --help >/dev/null 2>&1; then PROFILE_CMD=(profile); else PROFILE_CMD=(provider profile); fi
trap cleanup EXIT
t 60 openshell sandbox delete "$SBX" >/dev/null 2>&1 || true
t 60 openshell provider delete "$PROV" >/dev/null 2>&1 || true

# 1. the PR head, with the base branch's history, in a throwaway directory
# The clone runs on this machine with your own git credentials; it must never stop to ask for a username or password. Use an SSH URL (git@github.com:<owner>/<repo>.git) or a
# credential helper you already set up (gh auth setup-git). A prompt-free failure is reported below.
export GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/true SSH_ASKPASS=/bin/true GIT_SSH_COMMAND="${GIT_SSH_COMMAND:-ssh -o BatchMode=yes}"
REPO_NAME="$(basename "${REPO_URL%.git}")"; SLUG="$(basename "$(dirname "${REPO_URL%.git}")")/$REPO_NAME"
W="$OUT/work"; mkdir -p "$W/$REPO_NAME"
# Each step is logged by name, so a failure says which one (an empty log used to hide it).
C="$W/$REPO_NAME"; : >"$OUT/clone.log"
step() { local name=$1; shift; echo "== $name" >>"$OUT/clone.log"; "$@" >>"$OUT/clone.log" 2>&1 || { fail "$name failed (see $OUT/clone.log; private repo? use REPO_URL=git@github.com:<owner>/<repo>.git or run gh auth setup-git)"; exit 1; }; }
step "git clone $REPO_URL" t 300 git clone -q --origin origin "$REPO_URL" "$C"
step "git fetch origin pull/$PR/head" t 300 git -C "$C" fetch -q origin "pull/$PR/head"
step "git checkout FETCH_HEAD" t 60 git -C "$C" checkout -q FETCH_HEAD
step "base ref origin/$BASE exists (branches: $(git -C "$C" branch -r 2>/dev/null | tr -d ' ' | tr '
' ' '))" t 30 git -C "$C" rev-parse --verify "refs/remotes/origin/$BASE"
pass "PR $PR checked out, origin/$BASE present"

# The PR title, description and base, the way openshell-sandbox's sandbox.sh leaves them in the clone (pr-context.md). The review skill has no gh in the sandbox, so this is its only source of intent.
if command -v gh >/dev/null 2>&1 && t 60 gh pr view "$PR" --repo "$SLUG" --json title,body,baseRefName >"$OUT/pr.json" 2>>"$OUT/clone.log"; then
  { echo "# $(jq -r .title "$OUT/pr.json")"; echo; echo "**Base:** $(jq -r .baseRefName "$OUT/pr.json")"; echo; jq -r .body "$OUT/pr.json" | head -c 20000; } >"$C/pr-context.md"
  pass "pr-context.md written (title, base, description)"
else
  printf '# PR %s\n\n**Base:** %s\n' "$PR" "$BASE" >"$C/pr-context.md"; echo "SKIP PR description (no gh on this host, or gh could not read the PR): the review runs with no stated intent"
fi

# 2. profile, provider, sandbox (as spike/run.sh)
t 60 openshell "${PROFILE_CMD[@]}" import -f "$SPIKE/provider-profile.yaml" >"$OUT/profile-import.log" 2>&1 && pass "profile import" || { fail "profile import (see $OUT/profile-import.log; a Phase 0 profile with the same id may exist: that is fine, then re-run with it removed)"; exit 1; }
t 60 openshell provider create --name "$PROV" --type "$PROFILE" --credential CLAUDE_CODE_OAUTH_TOKEN >"$OUT/provider.log" 2>&1 && pass "provider create" || { fail "provider create (see $OUT/provider.log)"; exit 1; }
START=$(date +%s.%N)
if t 600 openshell sandbox create --name "$SBX" --from "$IMAGE" --provider "$PROV" --policy "$SPIKE/policy.yaml" --detach -- sleep 3600 >"$OUT/create.log" 2>&1; then
  pass "sandbox create"; measure "cold_start_seconds=$(awk -v a="$START" -v b="$(date +%s.%N)" 'BEGIN{printf "%.1f", b-a}')"
else
  fail "sandbox create (see $OUT/create.log)"; t 30 kubectl -n "$NS" get events --sort-by=.lastTimestamp 2>/dev/null | grep -F "$SBX" | tail -8 || true; exit 1
fi

# 3. upload the checkout to /sandbox/source/<repo> (the destination is the parent: the uploaded directory's name is the target name)
if t 600 openshell sandbox upload "$SBX" --no-git-ignore "$W/$REPO_NAME" /sandbox/source >"$OUT/upload.log" 2>&1; then pass "upload"; else fail "upload (see $OUT/upload.log)"; exit 1; fi

# resource sampling while the recipe runs
POD="$(t 30 kubectl -n "$NS" get pods -o name 2>/dev/null | grep -F "$SBX" | head -1 | sed 's#^pod/##' || true)"
: >"$OUT/top.log"
if [ -n "$POD" ]; then ( for _ in $(seq 1 700); do timeout 15 kubectl -n "$NS" top pod "$POD" --no-headers >>"$OUT/top.log" 2>/dev/null </dev/null || true; sleep 5; done ) & SAMPLER=$!; else SAMPLER=""; fi

# 4. the recipe, detached (setsid, output to recipe.log, exit code to rc) and polled, exactly as openshell-sandbox's pr-autoreview.py runs one: a single long
# `sandbox exec` drops when idle, and killing the local client does not stop the command inside. Starting it is one short exec; so is each poll.
RSTART=$(date +%s)
TOKEN="run-$RSTART"
SBX_ENV=(--env HOME=/tmp/home --env CLAUDE_CONFIG_DIR=/tmp/home/.claude --env CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 --env DISABLE_TELEMETRY=1 --env DISABLE_AUTOUPDATER=1)
START_SH="set -e; mkdir -p /tmp/home /sandbox/files /sandbox/run; cd /sandbox/run; rm -f rc rc.tmp pid recipe.log; echo '$TOKEN' > token; cd /sandbox/source; setsid bash -c 'recipe.sh \"\$1\" \"\$2\" \"\$3\" > /sandbox/run/recipe.log 2>&1; echo \$? > /sandbox/run/rc.tmp && mv /sandbox/run/rc.tmp /sandbox/run/rc' recipe '$SLUG' '$PR' 'origin/$BASE' < /dev/null > /dev/null 2>&1 & echo \$! > /sandbox/run/pid"
STATUS_SH='cd /sandbox/run 2>/dev/null || { echo absent; exit 0; }; if [ -f rc ]; then echo "done $(cat rc)"; exit 0; fi; p=$(cat pid 2>/dev/null); if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then echo running; else echo dead; fi'

# Preflight, before a review is paid for: does a headless agent that the ORCHESTRATOR spawns authenticate? It calls the plugin's own run_agent (the code that launches
# every selector, lens and validator agent, with the env it builds for them), so a credential lost between the sandbox env and those children fails here, in seconds.
PROBE_PY='import sys
sys.path.insert(0, "/opt/jewzaam-reviews")
from orchestrator import backend
r = backend.run_agent("Reply with the single word: ok", schema=None, model="focused", allowed_tools=[], cwd="/tmp")
print("PROBE error=%s category=%s cost_usd=%s" % (r.error, r.error_category, r.cost_usd))
sys.exit(1 if r.error else 0)'
if t 240 openshell sandbox exec -n "$SBX" --no-tty --timeout 200 "${SBX_ENV[@]}" --env REVIEW_ORCHESTRATOR_HARNESS=claude --env REVIEW_ORCHESTRATOR_MODEL_FOCUSED=haiku -- python3 -c "$PROBE_PY" >"$OUT/agent-probe.log" 2>&1; then
  pass "an orchestrator-spawned agent authenticates"
else
  fail "an orchestrator-spawned agent does not authenticate (see $OUT/agent-probe.log): not starting the review"; exit 1
fi
RC=""
if t 120 openshell sandbox exec -n "$SBX" --no-tty --timeout 100 "${SBX_ENV[@]}" -- sh -c "$START_SH" >"$OUT/recipe-start.log" 2>&1; then
  while [ $(( $(date +%s) - RSTART )) -lt 3300 ]; do
    sleep 30
    ST="$(t 60 openshell sandbox exec -n "$SBX" --no-tty --timeout 50 -- sh -c "$STATUS_SH" 2>/dev/null | tail -1 || true)"
    case "$ST" in
      "done "*) RC="${ST#done }"; break ;;
      dead|absent) RC="dead"; break ;;
    esac
  done
  t 60 openshell sandbox exec -n "$SBX" --no-tty --timeout 50 -- sh -c 'tail -n 40 /sandbox/run/recipe.log 2>/dev/null' >"$OUT/recipe.log" 2>&1 || true
  if [ "$RC" = 0 ]; then pass "recipe exit 0"; else fail "recipe did not finish cleanly (status: ${RC:-timed out after 55 min}; see $OUT/recipe.log)"; fi
else fail "recipe did not start (see $OUT/recipe-start.log)"; fi
measure "recipe_wall_seconds=$(( $(date +%s) - RSTART ))"
[ -n "$SAMPLER" ] && kill "$SAMPLER" 2>/dev/null || true

# Egress the policy refused during the run: this, not guessing, decides what (if anything) to add to spike/policy.yaml. The lines are kept in denied.txt.
t 60 openshell logs "$SBX" --since 3h >"$OUT/sandbox.log" 2>&1 || true
grep -Ei 'deny|denied' "$OUT/sandbox.log" 2>/dev/null | grep -v 'denied_action_count=0' >"$OUT/denied.txt" || true   # the supervisor's activity summaries carry denied_action_count=0 when nothing was denied: not a denial
measure "policy_denied_lines=$(wc -l <"$OUT/denied.txt") (see $OUT/denied.txt)"

# 5. bring the output home. out-stats.json (written by the recipe, a few hundred bytes) comes first and on its own, so the size of what the sandbox produced is
# reported even when the archive is cut off. The archive is capped at MAX_OUT_BYTES: a cap with no report would silently drop findings, so exceeding it is a FAIL
# that names the numbers. The archive is built by the agent, so it is untrusted: it is saved, listed, and extracted only when every member is a regular file or
# directory with a plain relative name (no symlink or hardlink, no absolute path, no "..").
MAX_OUT_BYTES="${MAX_OUT_BYTES:-52428800}"
mkdir -p "$OUT/out"
t 60 openshell sandbox exec -n "$SBX" --no-tty --timeout 50 -- sh -c 'head -c 65536 /sandbox/files/out-stats.json' >"$OUT/out-stats.json" 2>>"$OUT/fetch.err" || true
if jq -e . "$OUT/out-stats.json" >/dev/null 2>&1; then measure "out_files=$(jq -r .files "$OUT/out-stats.json") out_bytes=$(jq -r .bytes "$OUT/out-stats.json") cap_bytes=$MAX_OUT_BYTES"
else fail "no out-stats.json from the sandbox (the recipe did not finish; see $OUT/recipe.log)"; fi
t 300 openshell sandbox exec -n "$SBX" --no-tty --timeout 280 -- sh -c "cd /sandbox/files && tar -cf - . | head -c $((MAX_OUT_BYTES + 1)) | base64 -w0" 2>>"$OUT/fetch.err" | base64 -d 2>/dev/null >"$OUT/out.tar" || true
if [ "$(stat -c %s "$OUT/out.tar" 2>/dev/null || echo 0)" -gt "$MAX_OUT_BYTES" ]; then
  fail "output truncated: the archive exceeds MAX_OUT_BYTES=$MAX_OUT_BYTES (the sandbox's own sizes are in $OUT/out-stats.json); nothing extracted, raise MAX_OUT_BYTES and re-run"
elif [ -s "$OUT/out.tar" ] && t 60 tar -tvf "$OUT/out.tar" >"$OUT/out.list" 2>>"$OUT/fetch.err" \
   && ! awk '{ if ($1 !~ /^[-d]/) bad = 1 } END { exit !bad }' "$OUT/out.list" \
   && ! t 60 tar -tf "$OUT/out.tar" | grep -Eq '(^|/)\.\.(/|$)|^/'; then
  t 120 tar -xf "$OUT/out.tar" -C "$OUT/out" --no-same-owner --no-same-permissions --no-overwrite-dir 2>>"$OUT/fetch.err" && pass "output archive vetted and extracted" || fail "output archive extract (see $OUT/fetch.err)"
else fail "output archive missing or rejected (a member that is not a plain file or directory, or an unsafe name; see $OUT/out.list)"; fi
rm -f "$OUT/out.tar"
ls "$OUT"/out/Findings-review*.json >/dev/null 2>&1 && pass "Findings-review*.json copied out" || fail "no Findings-review*.json in the output"
if [ -s "$OUT/out/03-apply.json" ] && [ "$(jq -r '.verify' "$OUT/out/03-apply.json" 2>/dev/null)" = PASS ]; then pass "03-apply.json verify PASS"; else fail "03-apply.json missing or verify not PASS"; fi

# 6. token must not be in what came back
if find "$OUT/out" -type f -exec cat {} + 2>/dev/null | awk 'BEGIN { t = ENVIRON["CLAUDE_CODE_OAUTH_TOKEN"] } index($0, t) { f = 1 } END { exit !f }'; then fail "raw token found in the output"; else pass "raw token not in the output"; fi
awk 'NF>=3 && $2 ~ /m$/ {gsub("m","",$2); if ($2+0>c) c=$2+0} NF>=3 && $3 ~ /Mi$/ {gsub("Mi","",$3); if ($3+0>m) m=$3+0} END{printf "MEASURE pod_peak_cpu_millicores=%d pod_peak_mem_Mi=%d\n", c, m}' "$OUT/top.log"
echo "SUMMARY fails=$FAILS (read the findings in $OUT/out and compare them with a laptop run of the same PR)"
