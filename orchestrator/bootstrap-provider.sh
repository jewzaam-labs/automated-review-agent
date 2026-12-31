#!/usr/bin/env bash
# One-shot Job (same image): register the gateway, import the provider profile, create the provider that holds the Claude credential in the gateway.
# Idempotent: re-running converges. Needs CLAUDE_CODE_OAUTH_TOKEN and OPENSHELL_PROVIDER in the environment; the CLI reads the credential value from
# the named environment variable, never from argv, and this script never prints it.
#   FORCE_ROTATE=1           update the credential of an existing provider in place (default: an existing provider is left alone)
#   OPENSHELL_PROFILE_FILE   default /opt/orchestrator/provider-profile.yaml
# Optional local model backend: with both OPENSHELL_LOCAL_PROVIDER and REVIEW_ORCHESTRATOR_AUTH_TOKEN_LOCAL set, the same steps run for that provider
# (profile OPENSHELL_LOCAL_PROFILE_FILE, default /opt/orchestrator/local-model-profile.yaml). Either one unset: skipped, as before.
set -euo pipefail
here="$(dirname "$(readlink -f "$0")")"
# shellcheck source=register-gateway.sh
. "$here/register-gateway.sh"

: "${OPENSHELL_PROVIDER:?OPENSHELL_PROVIDER is required (the provider name sandboxes attach)}"
: "${CLAUDE_CODE_OAUTH_TOKEN:?CLAUDE_CODE_OAUTH_TOKEN is required}"
profile_file="${OPENSHELL_PROFILE_FILE:-/opt/orchestrator/provider-profile.yaml}"

# CLI output never reaches the log unscrubbed: a line holding a credential value is replaced.
scrub() { awk 'function red(t,  i) { while (t != "" && (i = index($0, t)) > 0) $0 = substr($0, 1, i - 1) "[redacted]" substr($0, i + length(t)) }
  { red(ENVIRON["CLAUDE_CODE_OAUTH_TOKEN"]); red(ENVIRON["REVIEW_ORCHESTRATOR_AUTH_TOKEN_LOCAL"]); print }'; }
# osh <cmd...>: bounded, no terminal; the scrubbed output is left in $out, the exit status in $rc (pipefail: the CLI's, not scrub's).
osh() { rc=0; out="$(timeout 90 "$@" </dev/null 2>&1 | scrub)" || rc=$?; }

register_gateway

# ensure <provider> <profile file> <credential env>: import the profile, then create the provider (or rotate it with FORCE_ROTATE=1).
ensure() {
  local provider="$1" profile_file="$2" cred="$3" profile_id
  profile_id="$(sed -n 's/^id:[[:space:]]*//p' "$profile_file" | head -1 | tr -d '\r"'"'"' ')"
  [ -n "$profile_id" ] || { echo "bootstrap: no id: in $profile_file" >&2; exit 1; }
  # Profile: importing one that exists is fine (changing the definition of an existing id needs a delete by hand, never while a provider uses it).
  osh openshell profile import -f "$profile_file"
  if [ "$rc" -eq 0 ]; then echo "bootstrap: profile $profile_id imported" >&2
  elif printf '%s' "$out" | grep -qi 'already exists'; then echo "bootstrap: profile $profile_id already exists" >&2
  else echo "bootstrap: profile import failed (exit $rc): $(printf '%s' "$out" | tail -n 5)" >&2; exit 1; fi

  # Provider: create when absent; when present leave it alone unless FORCE_ROTATE=1 (then update the credential in place: no delete, so no sandbox loses it).
  if timeout 60 openshell provider get "$provider" </dev/null >/dev/null 2>&1; then
    if [ "${FORCE_ROTATE:-0}" = "1" ]; then
      osh openshell provider update "$provider" --credential "$cred"
      [ "$rc" -eq 0 ] || { echo "bootstrap: provider update failed (exit $rc): $(printf '%s' "$out" | tail -n 5)" >&2; exit 1; }
      echo "bootstrap: provider $provider credential rotated" >&2
    else
      echo "bootstrap: provider $provider exists, left alone (FORCE_ROTATE=1 rotates the credential)" >&2
    fi
  else
    osh openshell provider create --name "$provider" --type "$profile_id" --credential "$cred"
    [ "$rc" -eq 0 ] || { echo "bootstrap: provider create failed (exit $rc): $(printf '%s' "$out" | tail -n 5)" >&2; exit 1; }
    echo "bootstrap: provider $provider created" >&2
  fi
}

ensure "$OPENSHELL_PROVIDER" "$profile_file" CLAUDE_CODE_OAUTH_TOKEN
if [ -n "${OPENSHELL_LOCAL_PROVIDER:-}" ] && [ -n "${REVIEW_ORCHESTRATOR_AUTH_TOKEN_LOCAL:-}" ]; then
  ensure "$OPENSHELL_LOCAL_PROVIDER" "${OPENSHELL_LOCAL_PROFILE_FILE:-/opt/orchestrator/local-model-profile.yaml}" REVIEW_ORCHESTRATOR_AUTH_TOKEN_LOCAL
else
  echo "bootstrap: local model provider skipped (OPENSHELL_LOCAL_PROVIDER or its key unset)" >&2
fi
