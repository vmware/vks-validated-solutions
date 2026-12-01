"""The Kubernetes operations around the existing FCD cutover script."""

import json
from pathlib import Path
import re

from . import sample
from .kube import BACKUP_LABEL, RUN_LABEL, Problem, manifest, wait_for


def backup_location(cluster, writable=False):
    loc = cluster.get("backupstoragelocations.velero.io", cluster.location, cluster.velero)
    if loc.get("status", {}).get("phase") != "Available":
        raise Problem(f"Velero storage location {cluster.context}/{cluster.location} is unavailable")
    spec = loc["spec"]
    if writable and spec.get("accessMode") == "ReadOnly":
        raise Problem("The source Velero backup location is read-only")
    store = spec.get("objectStorage", {})
    return spec["provider"], store.get("bucket"), store.get("prefix", "").strip("/")


def preview_storage(settings, workload, run):
    """Preview both requests without persisting a registration or provisioning a claim."""
    supervisor = settings.supervisor
    # CNS creates the PVC later. A dry run of RegisterVolume alone misses PVC
    # admission failures that would otherwise surface after source cutover.
    supervisor.create(manifest("v1", "PersistentVolumeClaim", "probe-"+run, supervisor.namespace, run, {
        "accessModes": ["ReadWriteOnce"], "volumeMode": "Filesystem", "storageClassName": settings.policy,
        "volumeName": "static-pv-" + workload["fcd"].lower(),
        "resources": {"requests": {"storage": workload["capacity"]}}}), dry=True)
    supervisor.create(manifest("cns.vmware.com/v1alpha1", "CnsRegisterVolume", "adopt-"+run,
                               supervisor.namespace, run, {"volumeID": workload["fcd"],
                               "accessMode": "ReadWriteOnce", "pvcName": "disk-"+run}), dry=True)


def preflight(settings, plan):
    source, target, supervisor = settings.source, settings.destination, settings.supervisor
    run, w = plan["id"], plan["workload"]
    preview_storage(settings, w, run)
    if settings.mode == "supervisor":
        # The final binding UIDs exist only after adoption. A server-side dry
        # run can already check create permission and the installed CRD schema.
        def probe_binding(cluster, role):
            return {"clusterUID": plan["clusters"][role], "namespace": cluster.namespace,
                    "pvc": "probe-" + run, "pvcUID": run, "pv": "probe-" + run, "pvUID": run}

        contract = {"sourceNamespace": source.namespace, "deployment": w["name"], "backupName": "backup-" + run,
                    "backupRunUID": run, "fcdID": w["fcd"], "filesystem": plan["filesystem"],
                    "capacity": w["capacity"], "supervisor": probe_binding(supervisor, "supervisor"),
                    "destination": probe_binding(target, "destination")}
        probe = manifest("migration.vks.example/v1alpha1", "FCDHandoff", "probe-" + run,
                         supervisor.namespace, run, contract)
        if supervisor.create(probe, dry=True)["spec"].get("backupRunUID") != run:
            raise Problem("Upgrade the Supervisor handoff CRD to the console-compatible version")
    if backup_location(source, writable=True) != backup_location(target):
        raise Problem("Source and destination Velero must share the provider, bucket and prefix")
    req = target.create(manifest("velero.io/v1", "ServerStatusRequest", "plugins-"+run,
                                 target.velero, run, {}))
    def plugins():
        status = target.owned("serverstatusrequests.velero.io", req).get("status", {})
        if status.get("phase") != "Processed":
            return False
        if not any(p["name"] == "migration.vks.example/check-deployment" and
                   p["kind"] == "RestoreItemAction" for p in status.get("plugins", [])):
            raise Problem("The destination Velero server has not registered the FCD restore plugin")
        return True
    wait_for("destination plugin discovery", plugins, 75)


def protect_snapshot(cluster, plan):
    snapshot = manifest("snapshot.storage.k8s.io/v1", "VolumeSnapshot", "protect-"+plan["id"],
                        cluster.namespace, plan["id"], {"volumeSnapshotClassName": plan["snapshotClass"],
                        "source": {"persistentVolumeClaimName": plan["workload"]["claims"][0]}})
    created = cluster.create(snapshot)
    def ready():
        current = cluster.owned("volumesnapshots.snapshot.storage.k8s.io", created)
        status = current.get("status", {})
        if status.get("error"):
            raise Problem("Source snapshot failed: " + str(status["error"].get("message", "")))
        return current if status.get("readyToUse") and status.get("boundVolumeSnapshotContentName") else None
    return wait_for("a ready, bound source snapshot", ready, 600)


def finished(cluster, resource, created):
    def progress():
        live = cluster.owned(resource, created)
        status = live.get("status", {})
        phase = status.get("phase")
        if phase in ("Failed", "FailedValidation", "PartiallyFailed"):
            raise Problem(f"{resource}/{created['metadata']['name']} reported {phase}. Inspect its Velero log.")
        if phase == "Completed":
            if status.get("errors", 0):
                raise Problem(f"{resource} completed with errors")
            return live
        return None
    return wait_for(f"{resource} completion", progress, 600)


def backup(settings, plan):
    source, target = settings.source, settings.destination
    run = plan["id"]
    spec = {"storageLocation": source.location, "includedNamespaces": [source.namespace],
            "includedResources": ["deployments.apps"], "includeClusterResources": False,
            "snapshotVolumes": False, "defaultVolumesToFsBackup": False,
            "labelSelector": {"matchLabels": {BACKUP_LABEL: run}}}
    requested = manifest("velero.io/v1", "Backup", "backup-"+run, source.velero, run, spec)
    created = source.create(requested)
    result = finished(source, "backups.velero.io", created)
    progress = result["status"].get("progress", {})
    if progress.get("itemsBackedUp") != 1 or progress.get("totalItems") != 1:
        raise Problem("The backup must contain exactly the reviewed Deployment")
    def synced():
        obj = target.get("backups.velero.io", requested["metadata"]["name"], target.velero, optional=True)
        if obj is None:
            return None
        # The backup sync controller assigns a new Kubernetes UID and the local
        # location name. Our random run label and workload selector travel with it.
        expected = dict(spec, storageLocation=target.location)
        if (obj["metadata"].get("labels", {}).get(RUN_LABEL) != run or obj["metadata"].get("deletionTimestamp")
                or any(obj["spec"].get(key) != value for key, value in expected.items())):
            raise Problem("Destination backup does not match the backup created by this run")
        return obj if obj.get("status", {}).get("phase") == "Completed" else None
    return result, wait_for("the reviewed backup to sync to destination Velero", synced, 600)


def file_path(value):
    parts = value.split("/") if isinstance(value, str) else []
    if not parts or any(p in ("", ".", "..") for p in parts) or not value.isprintable() or len(value) > 1024:
        raise Problem("Supply a relative path to one regular file on the volume")
    return value


def verification_options(data):
    # Older console clients sent a path without a mode.
    mode = data.get("verification", "file" if data.get("file") else "none")
    if mode not in ("none", "sample", "file"):
        raise Problem("Choose a supported content verification method")
    if mode != "file":
        if data.get("file") or data.get("expectedSHA256"):
            raise Problem("A path or expected SHA-256 requires file verification")
        return {"verification": mode}
    expected = data.get("expectedSHA256", "")
    if not isinstance(expected, str) or (expected and not re.fullmatch("[0-9a-f]{64}", expected)):
        raise Problem("The optional SHA-256 must be 64 lowercase hexadecimal digits")
    return {"verification": mode, "file": file_path(data.get("file")), "expectedSHA256": expected}


def read_volume(cluster, plan, side, pvc_uid, image, argv, parse):
    """Keep the claimed disk pinned, and remove successful readers after collecting evidence."""
    run, claim = plan["id"], plan["workload"]["claims"][0]
    def check_claim():
        pvc = cluster.get("pvc", claim, cluster.namespace)
        if pvc["metadata"]["uid"] != pvc_uid or pvc["metadata"].get("deletionTimestamp") or pvc["status"]["phase"] != "Bound":
            raise Problem("The checksum reader's claim changed identity or binding")
    check_claim()
    pod = manifest("v1", "Pod", f"read-{side}-{run}", cluster.namespace, run, {
        "restartPolicy": "Never", "automountServiceAccountToken": False, "activeDeadlineSeconds": 300,
        "securityContext": {"runAsNonRoot": True, "runAsUser": 65532, "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [{"name": "reader", "image": image, "command": argv,
                        "securityContext": {"readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                            "capabilities": {"drop": ["ALL"]}},
                        "volumeMounts": [{"name": "data", "mountPath": "/data", "readOnly": True}]}],
        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": claim, "readOnly": True}}]})
    created = cluster.create(pod)
    def done():
        state = cluster.owned("pod", created).get("status", {}).get("phase")
        if state == "Failed":
            raise Problem(f"The {side} checksum reader failed. Its Pod is retained for diagnosis.")
        return state == "Succeeded"
    wait_for(f"{side} read-only checksum", done, 330)
    check_claim()
    output = cluster.cli("logs", created["metadata"]["name"], "-c", "reader", "-n", cluster.namespace).strip()
    result = parse(output)
    cluster.delete_reader(created)
    return result


def checksum(cluster, plan, side, pvc_uid, image):
    # The path is an argument, never shell source. Reject symlinks escaping the mount.
    read_file = ('file=$(readlink -f "/data/$1") || exit 1; '
                 'case "$file" in /data/*) test -f "$file" && sha256sum < "$file";; *) exit 1;; esac')
    def parse(output):
        match = re.fullmatch(r"([0-9a-f]{64})\s+-", output)
        if not match:
            raise Problem(f"The {side} reader did not return a SHA-256 checksum")
        return match[1]
    return read_volume(cluster, plan, side, pvc_uid, image, ["sh", "-ec", read_file, "reader", plan["file"]], parse)


def sampled_content(cluster, plan, side, pvc_uid, image):
    def parse(output):
        try:
            report = json.loads(output)
        except ValueError as exc:
            raise Problem(f"The {side} reader returned an invalid sample") from exc
        if (not isinstance(report, dict) or set(report) != {"algorithm", "sha256", "files", "bytes"}
                or report["algorithm"] != sample.ALGORITHM or not isinstance(report["sha256"], str)
                or not re.fullmatch("[0-9a-f]{64}", report["sha256"])
                or type(report["files"]) is not int or not 1 <= report["files"] <= sample.MAX_FILES
                or type(report["bytes"]) is not int or not report["files"] <= report["bytes"] <= sample.MAX_BYTES):
            raise Problem(f"The {side} reader returned an invalid sample")
        return report
    program = Path(sample.__file__).read_text()
    return read_volume(cluster, plan, side, pvc_uid, image, ["python3", "-I", "-B", "-c", program, "/data"], parse)
