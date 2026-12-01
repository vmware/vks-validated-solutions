"""One migration follows the same storage cutover as the command-line walkthrough."""

import json
import os
import signal
import subprocess

from . import discovery, operations
from .kube import (BACKUP_LABEL, PROTOTYPE, RUN_UID, SCRIPT, Problem, command,
                   wait_for, write_json)


def adopt(settings, plan, directory):
    """Bash owns retention, conditional deletion, detachment, registration and binding."""
    source, target, supervisor = settings.source, settings.destination, settings.supervisor
    workload = plan["workload"]
    run = plan["id"]
    cluster_ids = plan["clusters"]
    # The original script also serves OpenShift users, hence the OCP names for
    # the non-VKS source. Pass the same pinned connections used in discovery.
    env = dict(os.environ)
    env.update(
        OCP_KUBECONFIG=source.kubeconfig,
        OCP_CONTEXT=source.context,
        VKS_KUBECONFIG=target.kubeconfig,
        VKS_CONTEXT=target.context,
        SUPERVISOR_KUBECONFIG=supervisor.kubeconfig,
        SUPERVISOR_CONTEXT=supervisor.context,
        SOURCE_NS=source.namespace,
        SUPERVISOR_NS=supervisor.namespace,
        TARGET_NS=target.namespace,
        PVC_NAME=workload["claims"][0],
        FSTYPE=plan["filesystem"],
        RUN_ID=run,
        REGISTER_NAME="adopt-" + run,
        SUPERVISOR_PVC_NAME="disk-" + run,
        VKS_PV_NAME="volume-" + run,
        OUTPUT_DIR=str(directory / "disk"),
        EXPECTED_SOURCE_PVC_UID=plan["approvedPVC"],
        EXPECTED_SOURCE_PV_UID=workload["pvUID"],
        EXPECTED_SOURCE_CLUSTER_UID=cluster_ids["source"],
        EXPECTED_VKS_CLUSTER_UID=cluster_ids["destination"],
        EXPECTED_SUPERVISOR_CLUSTER_UID=cluster_ids["supervisor"],
    )
    # Approval selects the discovered binding. Pass its FCD to the script on
    # stdin so it can compare the selection with its own fresh read of the PV.
    with (directory/"cutover.log").open("x") as log:
        proc = subprocess.Popen(["bash", str(SCRIPT)], env=env, stdin=subprocess.PIPE, stdout=log,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            proc.communicate(plan["approvedFCD"] + "\n", timeout=3600)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=15)
            raise Problem("Storage adoption timed out. Inspect the private cutover log and evidence.")
    if proc.returncode:
        raise Problem("The storage cutover stopped. Inspect cutover.log and disk/ before recovery.")


def evidence_request(settings, plan, directory):
    files = ["source-pvc.json", "source-pv.json", "supervisor-pvc.json", "supervisor-pv.json",
             "destination-pvc-bound.json", "destination-pv-bound.json"]
    args = ["jq", "-es", "--arg", "supervisorUID", plan["clusters"]["supervisor"], "--arg",
            "vksUID", plan["clusters"]["destination"], "--arg", "name", "handoff-"+plan["id"],
            "--arg", "deployment", plan["workload"]["name"], "--arg", "backup", "backup-"+plan["id"],
            "-f", str(PROTOTYPE/"config/from-evidence.jq"), *[str(directory/"disk"/f) for f in files]]
    request = json.loads(command(args))
    request["spec"]["backupRunUID"] = plan["id"]
    return request


def verify(settings, request):
    supervisor, target = settings.supervisor, settings.destination
    args = [settings.verifier, "--verify-stdin", "--supervisor-kubeconfig", supervisor.kubeconfig,
            "--supervisor-context", supervisor.context, "--supervisor-namespace", supervisor.namespace,
            "--vks-kubeconfig", target.kubeconfig, "--vks-context", target.context,
            "--vks-namespace", target.namespace, "--velero-namespace", target.velero]
    return json.loads(command(args, data=json.dumps(request), timeout=70))


def verified_request(settings, plan, directory):
    req = evidence_request(settings, plan, directory)
    if settings.mode == "supervisor":
        req = settings.supervisor.create(req)
        def prepared():
            live = settings.supervisor.owned("fcdhandoffs.migration.vks.example", req)
            status = live.get("status", {})
            if status.get("phase") == "Blocked":
                raise Problem("Supervisor handoff blocked: " + status.get("message", "see status"))
            if status.get("phase") == "Prepared" and status.get("observedGeneration") == live["metadata"]["generation"]:
                return status["restore"]
            return None
        draft = wait_for("Supervisor handoff verification", prepared, 120)
    else:
        # A local request is never posted to Kubernetes. Its run UUID serves the
        # same correlation role as the Supervisor-assigned custom-resource UID.
        req["metadata"]["uid"] = plan["id"]
        draft = verify(settings, req)
    write_json(directory/"handoff.json", req)
    write_json(directory/"restore.json", draft)
    return req, draft


def stopped_deployment(settings, plan, request, draft):
    target = settings.destination
    dep = target.get("deployment", plan["workload"]["name"], target.namespace)
    m = dep["metadata"]
    expected = request["metadata"]["uid"]
    if (m.get("deletionTimestamp") or m.get("annotations", {}).get(RUN_UID) != expected
            or m.get("labels", {}).get("velero.io/restore-name") != draft["metadata"]["name"]
            or m.get("labels", {}).get("velero.io/backup-name") != draft["spec"]["backupName"]
            or dep["spec"].get("replicas") != 0
            or discovery.claims_used(dep) != set(plan["workload"]["claims"])):
        raise Problem("Restored Deployment identity, claim, run annotation or replica count differs")
    return dep


def verify_content(settings, plan, side, pvc_uid, stage):
    mode = plan["verification"]
    if mode == "none":
        return
    cluster = getattr(settings, side)
    if mode == "sample":
        stage(f"Sampling {side} files")
        result = operations.sampled_content(cluster, plan, side, pvc_uid, settings.sample_reader_image)
        key = "Sample"
    else:
        stage(f"Reading {side} checksum")
        result = operations.checksum(cluster, plan, side, pvc_uid, settings.reader_image)
        key = "SHA256"
    plan[side + key] = result
    if side == "source" and plan.get("expectedSHA256") and result != plan["expectedSHA256"]:
        raise Problem("The source checksum differs from the supplied independent checksum")
    if side == "destination" and result != plan["source" + key]:
        raise Problem("Destination content verification differs from the quiesced source. The restore was stopped.")


def migrate(settings, plan, directory, stage):
    source, target = settings.source, settings.destination
    w = plan["workload"]
    stage("Preflight")
    discovery.reviewed(settings, plan)
    operations.preflight(settings, plan)

    stage("Quiescing source")
    current = source.get("deployment", w["name"], source.namespace)
    if (current["metadata"]["uid"] != w["deploymentUID"] or current["metadata"]["generation"] != w["generation"]
            or current["spec"].get("replicas", 1) != w["replicas"]
            or current["metadata"].get("labels", {}).get(BACKUP_LABEL, "") != w["backupRun"]):
        raise Problem("Source Deployment changed before quiescing")
    write_json(directory/"source-deployment.json", current)
    stopped = source.scale(current, 0, backup_run=plan["id"])
    plan["quiescedGeneration"] = stopped["metadata"]["generation"]
    def drained():
        d = source.owned("deployment", stopped)
        if (d["spec"].get("replicas") != 0 or d["metadata"]["generation"] != plan["quiescedGeneration"]
                or d["metadata"].get("labels", {}).get(BACKUP_LABEL) != plan["id"]):
            raise Problem("The source Deployment changed while quiescing")
        return (d.get("status", {}).get("observedGeneration") == plan["quiescedGeneration"] and
                not any(w["claims"][0] in discovery.claims_used(p) for p in source.items("pod", source.namespace)))
    wait_for("source writers to stop", drained, 300)

    if plan["snapshotClass"]:
        stage("Protecting source snapshot")
        snap = operations.protect_snapshot(source, plan)
        write_json(directory/"snapshot.json", snap)
    verify_content(settings, plan, "source", w["pvcUID"], stage)
    stage("Backing up Deployment")
    src_backup, dst_backup = operations.backup(settings, plan)
    write_json(directory/"backup-source.json", src_backup)
    write_json(directory/"backup-destination.json", dst_backup)

    stage("Adopting FCD")
    discovery.reviewed(settings, plan, quiesced=True)
    for cluster, obj in ((source, src_backup), (target, dst_backup)):
        if cluster.owned("backups.velero.io", obj)["status"]["phase"] != "Completed":
            raise Problem("A reviewed metadata backup is no longer complete")
    if plan["snapshotClass"] and not source.owned("volumesnapshots.snapshot.storage.k8s.io", snap)["status"].get("readyToUse"):
        raise Problem("The rollback snapshot is no longer ready")
    adopt(settings, plan, directory)

    stage("Verifying storage bindings")
    request, draft = verified_request(settings, plan, directory)
    plan["bindingVerified"] = True
    verify_content(settings, plan, "destination", request["spec"]["destination"]["pvcUID"], stage)
    stage("Restoring Deployment")
    if verify(settings, request) != draft:
        raise Problem("The prepared restore differs from the current verified draft")
    if target.get("deployment", w["name"], target.namespace, optional=True):
        raise Problem("The destination Deployment name was taken during cutover")
    created = target.create(draft)
    result = operations.finished(target, "restores.velero.io", created)
    write_json(directory/"restore-result.json", result)
    dep = stopped_deployment(settings, plan, request, draft)
    plan["destinationDeploymentUID"] = dep["metadata"]["uid"]
    plan["destinationGeneration"] = dep["metadata"]["generation"]
    stage("Ready for sign-off", state="ready")


def activate(settings, plan, directory, stage):
    """Only an explicit sign-off may enable destination writers."""
    stage("Starting destination")
    if settings.identities() != plan["clusters"]:
        raise Problem("Cluster or namespace identity changed since the migration")
    # A rollback or reattachment between validation and sign-off makes starting
    # a second writer unsafe, even if the destination objects still look correct.
    w = plan["workload"]
    source = settings.source
    old = source.get("pv", w["pv"])
    stopped = source.get("deployment", w["name"], source.namespace)
    if (old["metadata"]["uid"] != w["pvUID"] or old["metadata"].get("deletionTimestamp") or
            old["status"]["phase"] != "Released" or
            old["spec"].get("persistentVolumeReclaimPolicy") != "Retain" or
            old["spec"].get("csi", {}).get("volumeHandle") != w["fcd"] or
            stopped["metadata"]["uid"] != w["deploymentUID"] or stopped["metadata"].get("deletionTimestamp") or
            stopped["spec"].get("replicas") != 0 or
            source.get("pvc", w["claims"][0], source.namespace, optional=True) or
            any(v["spec"].get("source", {}).get("persistentVolumeName") == w["pv"]
                for v in source.items("volumeattachments.storage.k8s.io"))):
        raise Problem("Source rollback state or detachment changed before sign-off")
    request = json.loads((directory/"handoff.json").read_text())
    draft = json.loads((directory/"restore.json").read_text())
    if verify(settings, request) != draft:
        raise Problem("Storage verification no longer matches the reviewed restore")
    dep = stopped_deployment(settings, plan, request, draft)
    if (dep["metadata"]["uid"] != plan["destinationDeploymentUID"] or
            dep["metadata"]["generation"] != plan["destinationGeneration"]):
        raise Problem("The restored Deployment changed after validation")
    consumers = settings.destination.items(discovery.WORKLOADS, settings.destination.namespace)
    if discovery.foreign_writers(dep, plan["workload"]["claims"][0], consumers):
        raise Problem("Another destination consumer now references this claim")
    replicas = plan["workload"]["replicas"]
    if replicas:
        desired = settings.destination.scale(dep, replicas)
        def available():
            d = settings.destination.owned("deployment", desired)
            if d["metadata"]["generation"] != desired["metadata"]["generation"]:
                raise Problem("The destination Deployment changed during startup")
            status = d.get("status", {})
            return (status.get("observedGeneration") == desired["metadata"]["generation"] and
                    status.get("updatedReplicas", 0) == replicas and status.get("availableReplicas", 0) == replicas)
        wait_for("destination replicas to become available", available, 300)
    stage("Complete", state="complete")
