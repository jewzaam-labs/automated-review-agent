#!/usr/bin/env bash
# Orchestrator container entrypoint: register the gateway, then run the worklist loop. All other configuration is environment
# (docs/orchestrator-deploy-contract.md). Required: GITHUB_TOKEN or the GitHub App pair (GITHUB_APP_ID, GITHUB_APP_PRIVATE_KEY_FILE; optional
# GITHUB_APP_INSTALLATION_ID), OPENSHELL_IMAGE, OPENSHELL_PROVIDER; the loop reports what is missing and exits 2.
set -euo pipefail
here="$(dirname "$(readlink -f "$0")")"
# shellcheck source=register-gateway.sh
. "$here/register-gateway.sh"

export ORCH_WATCH_FILE="${ORCH_WATCH_FILE:-/config/prs.txt}"
export OPENSHELL_POLICY="${OPENSHELL_POLICY:-/opt/orchestrator/policy.yaml}"
export ORCH_WORK_DIR="${ORCH_WORK_DIR:-/work}"
export REVIEWS_PLUGIN_DIR="${REVIEWS_PLUGIN_DIR:-/opt/jewzaam-reviews}"
mkdir -p "$ORCH_WORK_DIR"

register_gateway
cd /opt/orchestrator
[ $# -gt 0 ] || set -- --watch "$ORCH_WATCH_FILE"   # args (for example --quota) replace the default worklist mode
exec python -m orchestrator "$@"
