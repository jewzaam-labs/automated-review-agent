"""Kubernetes Sandbox CRs, only to remove one orphan: a CR the gateway has no record of (e.g. after a gateway DB wipe), which `openshell sandbox delete`
cannot reach (`no_op:already_absent`) and which makes every create of that name fail with 409 AlreadyExists. Stdlib, in-cluster service account."""
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.request

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
CR_PATH = "/apis/agents.x-k8s.io/v1beta1/namespaces/{ns}/sandboxes/{name}"  # served version in the CRD (gitops/apps/agent-sandbox/crd-sandboxes.yaml)
MANAGED_BY = ("openshell.ai/managed-by", "openshell")  # driver labels (openshell-core driver_utils.rs v0.1.13); a CR without them is not an OpenShell sandbox
NAME_LABEL = "openshell.ai/sandbox-name"
OWN_NAME = re.compile(r"^rw-[0-9a-f]{12}$")  # exactly what run.sandbox_name() makes for the watch Deployment


class Kube:
    def __init__(self, namespace: str, sa_dir: str = SA_DIR, http=None):
        self.ns, self.sa_dir = namespace, sa_dir
        self.http = http or self._http  # (method, path) -> (status, body bytes); tests replace it

    @classmethod
    def in_cluster(cls, namespace: str):
        """None when there is no service account token (automountServiceAccountToken false): the feature then does nothing."""
        return cls(namespace) if os.path.isfile(os.path.join(SA_DIR, "token")) and os.environ.get("KUBERNETES_SERVICE_HOST") else None

    def _http(self, method: str, path: str):
        with open(os.path.join(self.sa_dir, "token"), encoding="ascii") as f:
            token = f.read().strip()
        ctx = ssl.create_default_context(cafile=os.path.join(self.sa_dir, "ca.crt"))
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        url = f"https://{'[' + host + ']' if ':' in host else host}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}{path}"
        req = urllib.request.Request(url, method=method, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20, context=ctx) as r:
                return r.status, r.read(1 << 20)
        except urllib.error.HTTPError as e:
            return e.code, e.read(1 << 16)

    def get(self, name: str):
        st, body = self.http("GET", CR_PATH.format(ns=self.ns, name=name))
        return st, (json.loads(body) if st == 200 else None)

    def delete(self, name: str) -> int:
        return self.http("DELETE", CR_PATH.format(ns=self.ns, name=name))[0]


def _age_ok(cr: dict, before: float) -> bool:
    """The CR existed before this attempt began (RFC 3339 creationTimestamp, UTC)."""
    try:
        return time.mktime(time.strptime(cr["metadata"]["creationTimestamp"], "%Y-%m-%dT%H:%M:%SZ")) - time.timezone < before
    except (KeyError, TypeError, ValueError):
        return False


def clear_orphan_cr(kube, list_names, name: str, mode: str, attempt_started: float, log, metrics) -> bool:
    """Called only after create of `name` failed with AlreadyExists. Deletes the CR when ALL of: the name is the watch Deployment's own
    `rw-<12 hex>` (never `ra-`, never another name); the gateway lists no sandbox of that name (so no run, ours or anyone's, owns it);
    the CR carries the OpenShell managed-by and sandbox-name labels for that name; it was created before this attempt began.
    mode `on` deletes, `dry-run` only logs. Returns True when deleted."""
    if kube is None or mode == "off" or not OWN_NAME.match(name):
        return False

    def skip(why):
        log.warning("orphan sandbox CR kept", sandbox=name, why=why)
        metrics.inc("autoreview_orphan_reaps_total", kind="cr", result="skipped")
        return False
    try:
        if name in list_names():
            return skip("gateway knows it")
        st, cr = kube.get(name)
        if st == 404:
            return skip("already gone")
        if cr is None:
            return skip(f"get returned {st}")
        labels = (cr.get("metadata") or {}).get("labels") or {}
        if labels.get(MANAGED_BY[0]) != MANAGED_BY[1] or labels.get(NAME_LABEL) != name:
            return skip("not labelled as this OpenShell sandbox")
        if not _age_ok(cr, attempt_started):
            return skip("created after this attempt began")
        if mode != "on":
            log.warning("orphan sandbox CR would be deleted (dry run)", sandbox=name)
            metrics.inc("autoreview_orphan_reaps_total", kind="cr", result="dry_run")
            return False
        st = kube.delete(name)
    except Exception as e:  # noqa: BLE001 - best effort: the create failure is already being reported
        log.warning("orphan sandbox CR delete failed", sandbox=name, detail=type(e).__name__)
        metrics.inc("autoreview_orphan_reaps_total", kind="cr", result="failed")
        return False
    ok = st in (200, 202)
    log.warning("orphan sandbox CR deleted" if ok else "orphan sandbox CR delete failed", sandbox=name, status=st)
    metrics.inc("autoreview_orphan_reaps_total", kind="cr", result="deleted" if ok else "failed")
    return ok
