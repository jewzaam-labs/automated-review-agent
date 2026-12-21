#!/usr/bin/env bash
# Phase 0 spike runner. Prints PASS/FAIL (and MEASURE) lines only; command output
# goes to $OUT (no token is ever printed or written there by this script).
# Usage:  export IMAGE=ghcr.io/<owner>/<name>@sha256:<digest>
#         read -rs CLAUDE_CODE_OAUTH_TOKEN; export CLAUDE_CODE_OAUTH_TOKEN
#         bash spike/run.sh
# Optional: KEEP=1 keeps the sandbox/provider/profile for debugging.
set -euo pipefail

: "${IMAGE:?set IMAGE to the pushed image reference, by digest}"
: "${CLAUDE_CODE_OAUTH_TOKEN:?export CLAUDE_CODE_OAUTH_TOKEN in this shell (read -rs)}"
export OPENSHELL_WORKSPACE="${OPENSHELL_WORKSPACE:-openshell-sandboxes}"
NS="${NS:-openshell-sandboxes}"
GATEWAY="${GATEWAY:-k3s}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ID="ra-phase0-spike"   # distinctive fixed names (never a generic one a real sandbox might use):  a run that was interrupted leaves objects the next run can find and remove
SBX="$ID"
PROV="claude-oauth-$ID"
PROFILE="claude-code-oauth-spike"   # spike-unique id: deleting it can never hit a real profile
OUT="$(mktemp -d)"
FAILS=0
PROFILE_CMD=(profile)

# t <seconds> cmd...: every call has a timeout and never reads the terminal.
# STDIN=1 t ... keeps stdin (used to pass the token into the sandbox scan).
t() {
  local s=$1; shift
  if [ "${STDIN:-0}" = 1 ]; then timeout --kill-after=5 "$s" "$@"; else timeout --kill-after=5 "$s" "$@" </dev/null; fi
}
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; FAILS=$((FAILS + 1)); }
measure() { echo "MEASURE $*"; }
# sx <seconds> cmd...: run a command in the sandbox with the spike's environment.
sx() {
  local s=$1; shift
  t "$s" openshell sandbox exec -n "$SBX" --no-tty --timeout "$s" \
    --env HOME=/tmp/home --env CLAUDE_CONFIG_DIR=/tmp/home/.claude \
    --env CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 --env DISABLE_TELEMETRY=1 \
    --env DISABLE_AUTOUPDATER=1 -- "$@"
}

# Every captured file may contain raw tool output. Replace the exact token value (a literal match, not a regex) with [REDACTED] before the run ends.
redact_out() {
  [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && [ -d "$OUT" ] || return 0
  local f
  for f in "$OUT"/*; do
    [ -f "$f" ] || continue
    awk 'BEGIN { t = ENVIRON["CLAUDE_CODE_OAUTH_TOKEN"] } { while ((i = index($0, t)) > 0) $0 = substr($0, 1, i - 1) "[REDACTED]" substr($0, i + length(t)); print }' "$f" > "$f.red" && mv "$f.red" "$f"
  done
}

# del <label> cmd...: delete one spike object. "not found" is fine (never created); any other failure is a leftover and fails the run.
del() {
  local label=$1; shift
  : >"$OUT/cleanup.last"
  if t 60 "$@" >"$OUT/cleanup.last" 2>&1; then cat "$OUT/cleanup.last" >>"$OUT/cleanup.log"; return 0; fi
  cat "$OUT/cleanup.last" >>"$OUT/cleanup.log"
  if grep -qi 'not found\|notfound' "$OUT/cleanup.last"; then return 0; fi
  fail "cleanup incomplete: $label remains (delete it by hand; the provider holds the real token)"
}

cleanup() {
  local rc=$?
  if [ "${KEEP:-0}" = 1 ]; then redact_out; echo "KEEP=1: left $SBX, $PROV, $PROFILE in place; logs in $OUT (token value redacted)"; return; fi
  del "sandbox $SBX" openshell sandbox delete "$SBX"
  del "provider $PROV" openshell provider delete "$PROV"
  del "profile $PROFILE" openshell "${PROFILE_CMD[@]}" delete "$PROFILE"
  redact_out
  if [ "$FAILS" -eq 0 ] && [ "${KEEP_LOGS:-0}" != 1 ]; then rm -rf "$OUT"; echo "run passed: $OUT removed (KEEP_LOGS=1 keeps it)"
  else echo "logs in $OUT kept, token value redacted (verify with the list commands in docs/phase0-spike.md)"; [ "$rc" -ne 0 ] || exit 1; fi
}

# 0a. the cluster pulls anonymously: a private GHCR package or a digest that does not exist shows up in OpenShell only as "ConfigurationPending" for 300s, so check first.
case "$IMAGE" in
  ghcr.io/*@sha256:*)
    repo="${IMAGE#ghcr.io/}"; repo="${repo%@*}"; dig="${IMAGE#*@}"
    tok="$(t 20 curl -fsS "https://ghcr.io/token?scope=repository:${repo}:pull" 2>/dev/null | jq -r '.token // empty' || true)"
    code="$(t 30 curl -sS -o /dev/null -w '%{http_code}' -H "Authorization: Bearer ${tok}"       -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json'       "https://ghcr.io/v2/${repo}/manifests/${dig}" 2>/dev/null || true)"
    if [ "$code" = 200 ]; then pass "image is anonymously pullable"
    else fail "image not anonymously pullable (http ${code:-none}): the package is private, or ${dig:0:19}... does not exist (rebuild, push, use the new digest)"; exit 1; fi ;;
  *) echo "SKIP image pull check (not a ghcr.io digest reference)" ;;
esac

# 0. preflight: gateway, CLI shape
t 30 openshell gateway select "$GATEWAY" >"$OUT/gateway.log" 2>&1 && pass "gateway $GATEWAY selected" || { fail "gateway $GATEWAY not selectable"; exit 1; }
if t 20 openshell profile --help >/dev/null 2>&1; then PROFILE_CMD=(profile); else PROFILE_CMD=(provider profile); fi
measure "cli=$(t 20 openshell --version 2>&1 | head -1) profile_cmd=${PROFILE_CMD[*]}"

# Clean up only after the gateway is selected and the profile command is known, and only this spike's own fixed-name objects.
trap cleanup EXIT
t 60 openshell sandbox delete "$SBX" >/dev/null 2>&1 || true
t 60 openshell provider delete "$PROV" >/dev/null 2>&1 || true
t 60 openshell "${PROFILE_CMD[@]}" delete "$PROFILE" >/dev/null 2>&1 || true

# 1. profile
t 30 openshell "${PROFILE_CMD[@]}" lint -f "$HERE/provider-profile.yaml" >"$OUT/profile-lint.log" 2>&1 && pass "profile lint" || { fail "profile lint (see $OUT/profile-lint.log)"; exit 1; }
t 60 openshell "${PROFILE_CMD[@]}" import -f "$HERE/provider-profile.yaml" >"$OUT/profile-import.log" 2>&1 && pass "profile import" || { fail "profile import (see $OUT/profile-import.log)"; exit 1; }

# 2. provider: value is read from the exported variable, not argv
t 60 openshell provider create --name "$PROV" --type "$PROFILE" --credential CLAUDE_CODE_OAUTH_TOKEN >"$OUT/provider.log" 2>&1 && pass "provider create" || { fail "provider create (see $OUT/provider.log)"; exit 1; }
# `policy lint` is in the 0.1.13 docs but not in CLI 0.1.9: skip it when the installed CLI lacks it (the gateway validates the policy at sandbox create anyway)
if t 20 openshell policy --help 2>&1 | grep -qw lint; then
  t 30 openshell policy lint "$HERE/policy.yaml" >"$OUT/policy-lint.log" 2>&1 && pass "policy lint" || { fail "policy lint (see $OUT/policy-lint.log)"; exit 1; }
else
  echo "SKIP policy lint (not in this CLI; gateway validates at sandbox create)"
fi

# 3. sandbox: cold start = wall time until `create` returns (workload ready)
START=$(date +%s.%N)
if t 600 openshell sandbox create --name "$SBX" --from "$IMAGE" --provider "$PROV" \
     --policy "$HERE/policy.yaml" --detach -- sleep 1800 >"$OUT/create.log" 2>&1; then
  END=$(date +%s.%N)
  pass "sandbox create"
  measure "cold_start_seconds=$(awk -v a="$START" -v b="$END" 'BEGIN{printf "%.1f", b-a}')"
else
  fail "sandbox create (see $OUT/create.log)"
  echo "--- pod events for $SBX (read-only):"
  t 30 kubectl -n "$NS" get events --sort-by=.lastTimestamp 2>/dev/null | grep -F "$SBX" | tail -8 || true
  exit 1
fi

# resource sampling in the background while claude runs
POD="$(t 30 kubectl -n "$NS" get pods -o name 2>/dev/null | grep -F "$SBX" | head -1 | sed 's#^pod/##' || true)"
SAMPLE="$OUT/top.log"; : >"$SAMPLE"
if [ -n "$POD" ]; then
  ( for _ in $(seq 1 30); do timeout 15 kubectl -n "$NS" top pod "$POD" --no-headers >>"$SAMPLE" 2>/dev/null </dev/null || true; sleep 4; done ) &
  SAMPLER=$!
else
  fail "sandbox pod not found by name in namespace $NS"; SAMPLER=""
fi

# 4. the completion
sx 30 sh -c 'mkdir -p /tmp/home' >/dev/null 2>&1 || true
CSTART=$(date +%s.%N)
if sx 180 claude -p "reply with the word ok" --max-turns 1 --no-session-persistence >"$OUT/claude.out" 2>"$OUT/claude.err"; then
  CEND=$(date +%s.%N)
  measure "claude_run_seconds=$(awk -v a="$CSTART" -v b="$CEND" 'BEGIN{printf "%.1f", b-a}')"
  if tr '[:upper:]' '[:lower:]' <"$OUT/claude.out" | grep -qw ok; then pass "completion returned"; else fail "claude exited 0 but output lacks 'ok' (see $OUT/claude.out)"; fi
else
  fail "claude -p failed (see $OUT/claude.err, $OUT/claude.out)"
fi

# 5. placeholder, not the real token, is what the sandbox holds
PH="$(sx 30 sh -c 'printenv CLAUDE_CODE_OAUTH_TOKEN | cut -c1-22' 2>/dev/null || true)"
if [ "$PH" = "openshell:resolve:env:" ]; then pass "sandbox env holds a placeholder (proxy path active)"; else fail "sandbox env value is not a placeholder (prefix check)"; fi

# 6. denied hosts: curl is not a permitted binary, node is; both must fail
for url in https://example.com https://api.github.com; do
  code="$(sx 40 curl -sS -o /dev/null -m 20 -w '%{http_code}' "$url" 2>/dev/null || true)"
  case "$code" in 2??|3??) fail "curl $url reached the host (http $code)";; *) pass "curl $url denied (http ${code:-none})";; esac
  if sx 40 node -e "fetch('$url',{signal:AbortSignal.timeout(20000)}).then(r=>process.exit(r.status<400?0:1),()=>process.exit(1))" >/dev/null 2>&1; then
    fail "node fetch $url reached the host"
  else
    pass "node fetch $url denied"
  fi
done

# 7. scans; the token goes in on stdin, matches are never printed, only counts
DIRS="/sandbox /tmp /home /etc /opt /run /var /root /usr/local"
# The scan shell reads the token into an unexported variable: never in a file or in the host argv.
N_ENV="$(printf '%s\n' "$CLAUDE_CODE_OAUTH_TOKEN" | STDIN=1 sx 40 sh -c 'read -r t; env | grep -cF -- "$t"; true' 2>/dev/null | tail -1 || true)"
N_FS="$(printf '%s\n' "$CLAUDE_CODE_OAUTH_TOKEN" | STDIN=1 sx 120 sh -c "read -r t; grep -rIlF -- \"\$t\" $DIRS 2>/dev/null | wc -l" 2>/dev/null | tail -1 || true)"
[ "${N_ENV:-x}" = 0 ] && pass "raw token not in sandbox environment" || fail "raw token scan env (count=${N_ENV:-error})"
[ "${N_FS:-x}" = 0 ] && pass "raw token not in sandbox filesystem" || fail "raw token scan fs (count=${N_FS:-error})"
GHRE='gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,}'
G_ENV="$(sx 40 sh -c "env | grep -cE '$GHRE'; true" 2>/dev/null | tail -1 || true)"
G_FS="$(sx 120 sh -c "grep -rIlE '$GHRE' $DIRS 2>/dev/null | wc -l" 2>/dev/null | tail -1 || true)"
[ "${G_ENV:-x}" = 0 ] && pass "no GitHub token pattern in environment" || fail "github pattern env (count=${G_ENV:-error})"
[ "${G_FS:-x}" = 0 ] && pass "no GitHub token pattern in filesystem" || fail "github pattern fs (count=${G_FS:-error})"

# 8. policy decisions in the gateway log (counts only)
t 60 openshell logs "$SBX" --since 15m >"$OUT/sandbox.log" 2>&1 || true
measure "log_deny_lines=$(grep -ci 'deny' "$OUT/sandbox.log" || true) log_credential_endpoint_mismatch=$(grep -c 'credential_endpoint_mismatch' "$OUT/sandbox.log" || true)"

# 9. resources
[ -n "${SAMPLER:-}" ] && { wait "$SAMPLER" 2>/dev/null || true; }
if [ -s "$SAMPLE" ]; then
  measure "pod_peak_cpu_millicores=$(awk '{gsub("m","",$2); if ($2+0>m) m=$2+0} END{print m+0}' "$SAMPLE") pod_peak_mem_Mi=$(awk '{gsub("Mi","",$3); if ($3+0>m) m=$3+0} END{print m+0}' "$SAMPLE") samples=$(wc -l <"$SAMPLE")"
else
  measure "pod_top=unavailable (metrics-server lag or pod name mismatch; run kubectl top by hand)"
fi

echo "SUMMARY fails=$FAILS"
[ "$FAILS" = 0 ]
