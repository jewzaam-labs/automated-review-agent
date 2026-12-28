#!/usr/bin/env bash
# Sourced by entrypoint.sh and bootstrap-provider.sh: register the OpenShell gateway in the CLI's config from env and the mounted client certificate.
# The CLI config lives under XDG_CONFIG_HOME (a writable tmpfs in the pod).
#
# The order matters: `openshell gateway add --local` first imports a CLI-generated bundle from OPENSHELL_LOCAL_TLS_DIR (default under
# ~/.local/state/openshell/tls) if one exists, and otherwise requires the client certificate to be on disk already, under
# $XDG_CONFIG_HOME/openshell/gateways/<name>/mtls (crates/openshell-cli/src/commands/gateway.rs, v0.1.13: import_local_package_mtls_bundle,
# mtls_certs_exist_for_gateway). So: place the mounted certificate there FIRST, point OPENSHELL_LOCAL_TLS_DIR at a directory that does not
# exist (nothing to import, so nothing overwrites the mounted certificate), then add.
#   OPENSHELL_GATEWAY_URL  default https://openshell.openshell.svc.cluster.local:8080
#   OPENSHELL_GATEWAY      the name to register under and select (default k3s); the orchestrator passes it to every CLI call
#   ORCH_MTLS_DIR          default /etc/orchestrator/mtls (ca.crt, tls.crt, tls.key)

reg_die() { echo "register-gateway: $*" >&2; exit 1; }

register_gateway() {
  local url="${OPENSHELL_GATEWAY_URL:-https://openshell.openshell.svc.cluster.local:8080}"
  local name="${OPENSHELL_GATEWAY:-k3s}"
  local src="${ORCH_MTLS_DIR:-/etc/orchestrator/mtls}"
  export OPENSHELL_GATEWAY="$name"
  export HOME="${HOME:-/home/orchestrator}"
  export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
  local f
  for f in ca.crt tls.crt tls.key; do
    [ -s "$src/$f" ] || reg_die "$src/$f is missing or empty (mount the client certificate Secret there)"
  done
  mkdir -p "$XDG_CONFIG_HOME/openshell"
  timeout 60 openshell gateway remove "$name" </dev/null >/dev/null 2>&1 || true   # a stale registration of the same name; none is the normal case
  local dir="$XDG_CONFIG_HOME/openshell/gateways/$name/mtls"
  mkdir -p "$dir"
  for f in ca.crt tls.crt tls.key; do cp -fL "$src/$f" "$dir/$f"; done   # -L: Secret mounts are symlinks; -f: replace the read-only (0440) copy a failed run left in the reused emptyDir
  chmod 600 "$dir/tls.key"
  OPENSHELL_LOCAL_TLS_DIR="$XDG_CONFIG_HOME/openshell/no-local-bundle" \
    timeout 60 openshell gateway add "$url" --local --name "$name" </dev/null || reg_die "gateway add $url failed"
  timeout 60 openshell gateway select "$name" </dev/null || reg_die "gateway select $name failed"
  echo "register-gateway: gateway $name registered for $url" >&2
}
