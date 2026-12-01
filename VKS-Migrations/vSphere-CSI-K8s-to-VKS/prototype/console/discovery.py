"""Read-only inventory of one non-VKS source namespace and its destination."""

from .kube import BACKUP_LABEL, DRIVER, Problem, direct_fcd, rwo_filesystem

WORKLOADS = "deployments.apps,replicasets.apps,statefulsets.apps,daemonsets.apps,replicationcontrollers,jobs.batch,cronjobs.batch,pods,horizontalpodautoscalers.autoscaling"


def pod_spec(obj):
    spec = obj.get("spec", {})
    if obj["kind"] == "Pod":
        return spec
    if obj["kind"] == "CronJob":
        spec = spec.get("jobTemplate", {}).get("spec", {})
    return spec.get("template", {}).get("spec", {})


def claims_used(obj):
    return {v["persistentVolumeClaim"]["claimName"] for v in pod_spec(obj).get("volumes", [])
            if "persistentVolumeClaim" in v}


def owner_uid(obj):
    return next((r["uid"] for r in obj["metadata"].get("ownerReferences", []) if r.get("controller")), None)


def foreign_writers(workload, claim, objects):
    """Pods belong to ReplicaSets; a name match alone cannot identify our writers."""
    uid = workload["metadata"]["uid"]
    replicasets = {r["metadata"]["uid"] for r in objects
                   if r["kind"] == "ReplicaSet" and owner_uid(r) == uid}
    return sorted(f"{r['kind']}/{r['metadata']['name']}" for r in objects
                  if claim in claims_used(r) and r["metadata"]["uid"] != uid
                  and not (r["kind"] == "ReplicaSet" and owner_uid(r) == uid)
                  and not (r["kind"] == "Pod" and owner_uid(r) in replicasets))


def snapshot_classes(source):
    if "snapshot.storage.k8s.io/v1" not in source.cli("api-versions").splitlines():
        return []
    return sorted(s["metadata"]["name"] for s in source.items("volumesnapshotclasses.snapshot.storage.k8s.io")
                  if s.get("driver") == DRIVER and not s["metadata"].get("deletionTimestamp"))


def describe_volume(row, pvc, pv):
    reasons = row["blockers"]
    cm, cs = pvc["metadata"], pvc["spec"]
    row["pvcUID"] = cm["uid"]
    if not pv:
        reasons.append("The claim has no bound persistent volume.")
        return
    pm, ps = pv["metadata"], pv["spec"]
    csi, ref = ps.get("csi", {}), ps.get("claimRef", {})
    row.update(pv=pm["name"], pvUID=pm["uid"], fcd=csi.get("volumeHandle", ""),
               filesystem=csi.get("fsType", ""), capacity=ps.get("capacity", {}).get("storage", ""),
               reclaim=ps.get("persistentVolumeReclaimPolicy", ""), storageClass=cs.get("storageClassName", ""))
    if not direct_fcd(ps):
        reasons.append("The PV must use vSphere CSI with a direct FCD UUID.")
    if not row["capacity"]:
        reasons.append("The PV must declare its capacity.")
    if not all(rwo_filesystem(s) for s in (ps, cs)):
        reasons.append("The PVC and PV must both be ReadWriteOnce filesystem volumes.")
    if (any(o.get("status", {}).get("phase") != "Bound" or o["metadata"].get("deletionTimestamp")
            for o in (pvc, pv)) or any(ref.get(k) != cm[k] for k in ("name", "uid", "namespace"))):
        reasons.append("The PVC and PV do not form a live bound pair.")


def scan(settings, running=None, *, preview=False):
    # A read-only preview can still show source workloads if another API is
    # unreachable. A migration always requires the complete route and inventory.
    route_blockers = []
    try:
        ids = settings.identities()
    except Problem as exc:
        if not preview:
            raise
        ids = {}
        route_blockers.append(str(exc))
    source, target = settings.source, settings.destination
    objects = source.items(WORKLOADS, source.namespace)
    pvcs = {p["metadata"]["name"]: p for p in source.items("pvc", source.namespace)}
    try:
        occupied = {(o["kind"], o["metadata"]["name"]) for o in target.items("deployments.apps,pvc", target.namespace)}
    except Problem as exc:
        if not preview:
            raise
        occupied = set()
        route_blockers.append(f"Could not check for existing objects in VKS namespace {target.namespace}. {exc}")
    deployments = [o for o in objects if o["kind"] == "Deployment"]
    rows = []
    volumes = {}
    for d in sorted(deployments, key=lambda o: o["metadata"]["name"]):
        m = d["metadata"]
        name, claims = m["name"], sorted(claims_used(d))
        reasons = []
        row = {"name": name, "deploymentUID": m["uid"], "generation": m["generation"],
               "replicas": d["spec"].get("replicas", 1), "claims": claims, "blockers": reasons}
        rows.append(row)
        if m.get("deletionTimestamp") or owner_uid(d):
            reasons.append("The Deployment is terminating or managed by another controller.")
        if d["spec"].get("paused"):
            reasons.append("The Deployment rollout is paused.")
        backup_run = m.get("labels", {}).get(BACKUP_LABEL, "")
        row["backupRun"] = backup_run
        if backup_run and backup_run != running:
            reasons.append("This Deployment already belongs to migration run " + backup_run)
        if any(o["kind"] == "HorizontalPodAutoscaler" and
               o["spec"]["scaleTargetRef"].get("kind") == "Deployment" and
               o["spec"]["scaleTargetRef"]["name"] == name for o in objects):
            reasons.append("A HorizontalPodAutoscaler targets this Deployment.")
        if any("ephemeral" in v for v in pod_spec(d).get("volumes", [])):
            reasons.append("Ephemeral PVC templates are outside this migration method.")
        if ("Deployment", name) in occupied:
            reasons.append("The destination Deployment name already exists.")
        if len(claims) != 1:
            reasons.append("Select a Deployment that references exactly one distinct PVC.")
            continue
        claim = claims[0]
        if ("PersistentVolumeClaim", claim) in occupied:
            reasons.append("The destination PVC name already exists.")
        others = foreign_writers(d, claim, objects)
        if others:
            reasons.append("Other consumers reference the claim: " + ", ".join(others))
        pvc = pvcs.get(claim)
        if pvc is None:
            reasons.append("The source PVC is missing.")
            continue
        pvname = pvc["spec"].get("volumeName")
        if pvname and pvname not in volumes:
            volumes[pvname] = source.get("pv", pvname)
        describe_volume(row, pvc, volumes.get(pvname))
    return {"clusters": ids, "snapshotClasses": snapshot_classes(source), "workloads": rows,
            "routeBlockers": route_blockers}


def reviewed(settings, plan, quiesced=False):
    fresh = scan(settings, running=plan["id"] if quiesced else None)
    if fresh["clusters"] != plan["clusters"] or fresh["snapshotClasses"] != plan["snapshotClasses"]:
        raise Problem("Cluster, namespace or snapshot class inventory changed. Review discovery again.")
    previous = plan["workload"]
    current = next((w for w in fresh["workloads"] if w["name"] == previous["name"]), None)
    if not current or current["blockers"]:
        raise Problem("The selected workload is no longer eligible: " +
                      "; ".join(current["blockers"] if current else ["Deployment missing"]))
    expected = dict(previous)
    if quiesced:
        expected.update(replicas=0, generation=plan["quiescedGeneration"], backupRun=plan["id"])
    if current != expected:
        raise Problem("The selected Deployment or storage identity changed since discovery.")
    return current
