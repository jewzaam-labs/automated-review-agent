#!/usr/bin/env bash
# One-shot Job (same image): register the gateway, import the provider profile, create the provider that holds the Claude credential in the gateway.
# Idempotent: re-running converges. Needs CLAUDE_CODE_OAUTH_TOKEN and OPENSHELL_PROVIDER in the environment; the CLI reads the credential value from
# the named environment variable, never from argv, and this script never prints it.
#   FORCE_ROTATE=1           update the credential of an existing provider in place (default: an existing provider is left alone)
#   OPENSHELL_PROFILE_FILE   default /opt/orchestrator/provider-profile.yaml
set -euo pipefail
here="$(dirname "$(readlink -f "$0")")"
# shellcheck source=register-gateway.sh
. "$here/register-gateway.sh"

: "${OPENSHELL_PROVIDER:?OPENSHELL_PROVIDER is required (the provider name sandboxes attach)}"
: "${CLAUDE_CODE_OAUTH_TOKEN:?CLAUDE_CODE_OAUTH_TOKEN is required}"
profile_file="${OPENSHELL_PROFILE_FILE:-/opt/orchestrator/provider-profile.yaml}"
profile_id="$(sed -n 's/^id:[[:space:]]*//p' "$profile_file" | head -1 | tr -d '\r"'"'"' ')"
[ -n "$profile_id" ] || { echo "bootstrap: no id: in $profile_file" >&2; exit 1; }

# CLI output never reaches the log unscrubbed: a line holding the credential value is replaced.
scrub() { awk 'BEGIN { t = ENVIRON["CLAUDE_CODE_OAUTH_TOKEN"] } { while (t != "" && (i = index($0, t)) > 0) $0 = substr($0, 1, i - 1) "[redacted]" substr($0, i + length(t)); print }'; }
# osh <cmd...>: bounded, no terminal; the scrubbed output is left in $out, the exit status in $rc (pipefail: the CLI's, not scrub's).
osh() { rc=0; out="$(timeout 90 "$@" </dev/null 2>&1 | scrub)" || rc=$?; }

register_gateway

# Profile: importing one that exists is fine (changing the definition of an existing id needs a delete by hand, never while a provider uses it).
osh openshell profile import -f "$profile_file"
if [ "$rc" -eq 0 ]; then echo "bootstrap: profile $profile_id imported" >&2
elif printf '%s' "$out" | grep -qi 'already exists'; then echo "bootstrap: profile $profile_id already exists" >&2
else echo "bootstrap: profile import failed (exit $rc): $(printf '%s' "$out" | tail -n 5)" >&2; exit 1; fi

# Provider: create when absent; when present leave it alone unless FORCE_ROTATE=1 (then update the credential in place: no delete, so no sandbox loses it).
if timeout 60 openshell provider get "$OPENSHELL_PROVIDER" </dev/null >/dev/null 2>&1; then
  if [ "${FORCE_ROTATE:-0}" = "1" ]; then
    osh openshell provider update "$OPENSHELL_PROVIDER" --credential CLAUDE_CODE_OAUTH_TOKEN
    [ "$rc" -eq 0 ] || { echo "bootstrap: provider update failed (exit $rc): $(printf '%s' "$out" | tail -n 5)" >&2; exit 1; }
    echo "bootstrap: provider $OPENSHELL_PROVIDER credential rotated" >&2
  else
    echo "bootstrap: provider $OPENSHELL_PROVIDER exists, left alone (FORCE_ROTATE=1 rotates the credential)" >&2
  fi
else
  osh openshell provider create --name "$OPENSHELL_PROVIDER" --type "$profile_id" --credential CLAUDE_CODE_OAUTH_TOKEN
  [ "$rc" -eq 0 ] || { echo "bootstrap: provider create failed (exit $rc): $(printf '%s' "$out" | tail -n 5)" >&2; exit 1; }
  echo "bootstrap: provider $OPENSHELL_PROVIDER created" >&2
fi
