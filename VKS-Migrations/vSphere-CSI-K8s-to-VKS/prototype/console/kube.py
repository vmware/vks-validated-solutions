"""Small, context-pinned Kubernetes operations shared by discovery and execution."""

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import re
import subprocess
import time

DRIVER = "csi.vsphere.vmware.com"
RUN_LABEL = "migration.vks.example/run"
RUN_UID = "migration.vks.example/run-uid"
BACKUP_LABEL = "migration.vks.example/backup-run"
UUID = re.compile(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
NAMESPACE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
PROTOTYPE = Path(__file__).resolve().parents[1]
SCRIPT = PROTOTYPE.parent / "scripts" / "zero-copy-migration-poc-script.sh"


class Problem(Exception):
    """An operator-visible problem. The caller records the current run stage."""


def direct_fcd(spec):
    csi = spec.get("csi", {})
    return csi.get("driver") == DRIVER and bool(UUID.fullmatch(csi.get("volumeHandle", "")))


def rwo_filesystem(spec):
    return spec.get("accessModes") == ["ReadWriteOnce"] and spec.get("volumeMode", "Filesystem") == "Filesystem"


def command(argv, *, data=None, timeout=30, env=None):
    try:
        result = subprocess.run(argv, input=data, capture_output=True, text=True,
                                env=env, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Problem(f"{Path(argv[0]).name} could not complete within its execution limits") from exc
    if result.returncode:
        # Raw manifests, kubeconfigs and command lines never go to the browser.
        lines = result.stderr.strip().splitlines()
        raise Problem((lines[-1][:600] if lines else f"{Path(argv[0]).name} exited {result.returncode}"))
    return result.stdout


def wait_for(description, probe, seconds):
    """A probe returns a value when ready and raises on a terminal failure."""
    deadline = time.monotonic() + seconds
    while True:
        result = probe()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise Problem(f"Timed out waiting for {description}")
        time.sleep(2)


@dataclass(frozen=True)
class Cluster:
    kubeconfig: str
    context: str
    namespace: str = ""
    velero: str = "velero"
    location: str = "default"

    def in_namespace(self, name):
        return replace(self, namespace=name)

    def cli(self, *args, data=None):
        return command(["kubectl", "--kubeconfig", self.kubeconfig, "--context", self.context,
                        "--request-timeout=15s", *args], data=data)

    def get(self, resource, name=None, namespace=None, optional=False):
        args = ["get", resource]
        if name:
            args.append(name)
        if namespace:
            args.extend(["-n", namespace])
        if optional:
            args.append("--ignore-not-found")
        data = self.cli(*args, "-o", "json")
        return json.loads(data) if data.strip() else None

    def items(self, resource, namespace=None):
        return self.get(resource, namespace=namespace)["items"]

    def create(self, manifest, dry=False):
        args = ["create", "-f", "-", "-o", "json"]
        if dry:
            args.append("--dry-run=server")
        return json.loads(self.cli(*args, data=json.dumps(manifest)))

    def scale(self, deployment, replicas, backup_run=None):
        meta = deployment["metadata"]
        # A recreation or a concurrent change must invalidate the reviewed write.
        patch = [{"op": "test", "path": "/metadata/uid", "value": meta["uid"]},
                 {"op": "test", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]},
                 {"op": "add", "path": "/spec/replicas", "value": replicas}]
        if backup_run:
            # Only the Deployment itself changes. Service selectors and Pod
            # template labels continue to refer to the application's own labels.
            labels = dict(meta.get("labels", {}))
            labels[BACKUP_LABEL] = backup_run
            patch.append({"op": "add", "path": "/metadata/labels", "value": labels})
        return json.loads(self.cli("patch", "deployment", meta["name"], "-n", self.namespace,
                                   "--type=json", "-p", json.dumps(patch), "-o", "json"))

    def owned(self, kind, created):
        meta = created["metadata"]
        live = self.get(kind, meta["name"], meta["namespace"])
        if live["metadata"]["uid"] != meta["uid"] or live["metadata"].get("deletionTimestamp"):
            raise Problem(f"{kind}/{meta['name']} was replaced or is terminating")
        return live

    def delete_reader(self, created):
        live = self.owned("pod", created)
        m = live["metadata"]
        if live["status"]["phase"] != "Succeeded" or not m.get("labels", {}).get(RUN_LABEL):
            raise Problem("Only a completed checksum reader owned by this run can be removed")
        opts = {"apiVersion": "v1", "kind": "DeleteOptions", "preconditions":
                {"uid": m["uid"], "resourceVersion": m["resourceVersion"]}}
        self.cli("delete", "--raw", f"/api/v1/namespaces/{m['namespace']}/pods/{m['name']}",
                 "-f", "-", data=json.dumps(opts))
        wait_for("checksum reader removal",
                 lambda: self.get("pod", m["name"], m["namespace"], optional=True) is None, 120)


def manifest(version, kind, name, namespace, run, spec):
    return {"apiVersion": version, "kind": kind, "metadata": {
        "name": name, "namespace": namespace, "labels": {RUN_LABEL: run}}, "spec": spec}


def write_json(path, value):
    """Replace the journal atomically, including on a sudden service restart."""
    temp = path.with_suffix(".tmp")
    with temp.open("w") as out:
        json.dump(value, out, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temp, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@dataclass(frozen=True)
class Settings:
    """Connections and namespaces pinned for one scan or migration."""

    source: Cluster
    supervisor: Cluster
    destination: Cluster
    policy: str
    verifier: str
    mode: str
    reader_image: str
    sample_reader_image: str

    def endpoints(self):
        def application(cluster):
            return {"context": cluster.context, "namespace": cluster.namespace,
                    "velero": cluster.velero, "location": cluster.location}
        return {"source": application(self.source), "destination": application(self.destination),
                "supervisor": {"context": self.supervisor.context, "namespace": self.supervisor.namespace},
                "storageClass": self.policy, "handoffMode": self.mode}

    def identities(self):
        ids = {}
        for role in ("source", "supervisor", "destination"):
            cluster = getattr(self, role)
            try:
                ids[role] = cluster.get("namespace", "kube-system")["metadata"]["uid"]
                ns = cluster.get("namespace", cluster.namespace)
            except Problem as exc:
                raise Problem(f"Could not verify {role} context {cluster.context} and namespace {cluster.namespace}. {exc}") from exc
            if ns.get("status", {}).get("phase") != "Active" or ns["metadata"].get("deletionTimestamp"):
                raise Problem(f"The {role} namespace is not active")
            ids[role + "Namespace"] = ns["metadata"]["uid"]
        if len({ids[k] for k in ("source", "supervisor", "destination")}) != 3:
            raise Problem("This method requires three distinct Kubernetes APIs")
        return ids
