"""Exercise destination discovery and CnsRegisterVolume as a signed-in SSO user."""

import argparse
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import quote, urlencode
import uuid

from console.kube import DRIVER, NAMESPACE, Problem, UUID, write_json
from .auth import OperatorSession, add_auth_arguments
from .fixture import create_disk


REGISTER_API = "cns.vmware.com/v1alpha1"
DNS_SUBDOMAIN = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*")


def request(client, method, path, body=None, *, optional=False):
    status, obj = client.request(method, path, body)
    if optional and status == 404:
        return None
    if not 200 <= status < 300:
        raise Problem(f"{method} {path}: HTTP {status} {obj.get('message', '')[:800]}")
    return obj


def items(client, path):
    """Follow Kubernetes continuation tokens so a large namespace is fully scanned."""
    result = []
    query = {"limit": 200}
    seen = set()
    for _ in range(100):
        obj = request(client, "GET", path + "?" + urlencode(query))
        result.extend(obj["items"])
        token = obj["metadata"].get("continue", "")
        if not token:
            return result
        if token in seen:
            raise Problem("Kubernetes returned a repeated pagination token")
        seen.add(token)
        query["continue"] = token
    raise Problem("Inventory exceeded the probe's 100-page limit")


def identity(client):
    # SelfSubjectReview reports the identity Kubernetes actually authorized.
    review = {"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"}
    info = request(client, "POST", "/apis/authentication.k8s.io/v1/selfsubjectreviews", review)
    user = info["status"]["userInfo"]["username"]
    if not user.lower().startswith("sso:") or not user[4:]:
        raise Problem("The Kubernetes API did not authenticate a vCenter SSO user")
    system_ns = request(client, "GET", "/api/v1/namespaces/kube-system")
    return {"user": user, "clusterUID": system_ns["metadata"]["uid"]}


def principal(name):
    name = name.lower().removeprefix("sso:")
    if "\\" in name:
        domain, user = name.split("\\", 1)
        return f"{user}@{domain}"
    return name


def choose_cluster(supervisor, namespace, selected):
    group = request(supervisor, "GET", "/apis/cluster.x-k8s.io")
    version = group["preferredVersion"]["groupVersion"]
    candidates = items(supervisor, f"/apis/{version}/namespaces/{namespace}/clusters")
    names = sorted(c["metadata"]["name"] for c in candidates)
    if selected is None and len(names) == 1:
        selected = names[0]
    matches = [c for c in candidates if c["metadata"]["name"] == selected]
    if len(matches) != 1:
        raise Problem(f"Select --cluster from the clusters in {namespace}: {', '.join(names) or '(none)'}")
    cluster = matches[0]
    if cluster["metadata"].get("deletionTimestamp"):
        raise Problem(f"Cluster {selected} is terminating")
    ep = cluster["spec"].get("controlPlaneEndpoint") or {}
    host, port = ep.get("host"), ep.get("port")
    if not host or not isinstance(port, int) or not 1 <= port <= 65535:
        raise Problem(f"Cluster {selected} has no usable control plane endpoint")
    if ":" in host:
        host = f"[{host}]"
    return names, selected, f"https://{host}:{port}"


class UnresolvedClaim(Exception):
    """Include stale, unbound and non-CSI claims in discovery without a backing FCD."""


def bound_volume(client, pvc):
    meta = pvc["metadata"]
    pv_name = pvc["spec"].get("volumeName")
    if not pv_name or meta.get("deletionTimestamp") or pvc.get("status", {}).get("phase") != "Bound":
        raise UnresolvedClaim(f"PVC {meta['name']} is not bound or is terminating")
    pv = request(client, "GET", "/api/v1/persistentvolumes/" + quote(pv_name, safe=""), optional=True)
    if not pv or pv["metadata"].get("deletionTimestamp") or pv.get("status", {}).get("phase") != "Bound":
        raise UnresolvedClaim(f"PV {pv_name} is missing, unbound or terminating")
    ref = pv["spec"].get("claimRef", {})
    if any(not meta.get(k) or ref.get(k) != meta[k] for k in ("namespace", "name", "uid")):
        raise UnresolvedClaim(f"PV {pv_name} refers to a different claim")
    csi = pv["spec"].get("csi", {})
    if csi.get("driver") != DRIVER or not csi.get("volumeHandle"):
        raise UnresolvedClaim(f"PV {pv_name} has no vSphere CSI handle")
    return pv_name, csi["volumeHandle"]


def describe_claim(guest, supervisor, sup_claims, pvc):
    row = {"pvc": pvc["metadata"]["name"], "phase": pvc.get("status", {}).get("phase"),
           "pv": pvc["spec"].get("volumeName")}
    try:
        # A VKS handle names a Supervisor PVC. Only the Supervisor's handle is an FCD.
        _, sup_name = bound_volume(guest, pvc)
        row["supervisorPVC"] = sup_name
        if sup_name not in sup_claims:
            raise UnresolvedClaim("Guest handle does not identify a PVC in the hosting namespace")
        pv_name, disk = bound_volume(supervisor, sup_claims[sup_name])
        if not UUID.fullmatch(disk):
            raise UnresolvedClaim(f"Supervisor PV {pv_name} does not identify an FCD UUID")
        row.update(supervisorPV=pv_name, fcd=disk)
    except UnresolvedClaim as exc:
        row["unresolved"] = str(exc)
    return row


def discover(session, args):
    supervisor = session.supervisor_client()
    sup_id = identity(supervisor)
    if args.sso_user and principal(args.sso_user) != principal(sup_id["user"]):
        raise Problem("Supervisor authenticated a different user from --sso-user")
    names, cluster, endpoint = choose_cluster(supervisor, args.namespace, args.cluster)
    guest = session.guest_client(args.namespace, cluster, endpoint)
    guest_id = identity(guest)
    if principal(guest_id["user"]) != principal(sup_id["user"]) or sup_id["clusterUID"] == guest_id["clusterUID"]:
        raise Problem("Expected the same SSO user on distinct Supervisor and guest clusters")

    resources = request(supervisor, "GET", "/apis/" + REGISTER_API)["resources"]
    if not any(r["name"] == "cnsregistervolumes" and r["namespaced"] and "create" in r["verbs"] for r in resources):
        raise Problem("The Supervisor does not serve namespaced CnsRegisterVolume creation")
    sup_path = f"/api/v1/namespaces/{args.namespace}/persistentvolumeclaims"
    sup_claims = {c["metadata"]["name"]: c for c in items(supervisor, sup_path)}
    request(guest, "GET", f"/api/v1/namespaces/{args.target_namespace}")
    guest_claims = items(guest, f"/api/v1/namespaces/{args.target_namespace}/persistentvolumeclaims")
    bindings = [describe_claim(guest, supervisor, sup_claims, pvc) for pvc in guest_claims]
    return supervisor, {"supervisor": sup_id, "vks": guest_id, "hostingNamespace": args.namespace,
                        "clusters": names, "selectedCluster": cluster, "supervisorPVCs": sorted(sup_claims),
                        "guestNamespace": args.target_namespace, "guestClaims": bindings}


def check_create(supervisor, namespace):
    attrs = {"verb": "create", "group": "cns.vmware.com", "resource": "cnsregistervolumes", "namespace": namespace}
    body = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
            "spec": {"resourceAttributes": attrs}}
    review = request(supervisor, "POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", body)
    if review["status"].get("allowed") is not True:
        raise Problem(f"The signed-in user cannot create CnsRegisterVolume in {namespace}")


def verify(supervisor, url, manifest, uid, timeout):
    """Wait for the controller and verify the binding belongs to this new disk."""
    meta, spec = manifest["metadata"], manifest["spec"]
    deadline = time.monotonic() + timeout
    pvc_url = f"/api/v1/namespaces/{meta['namespace']}/persistentvolumeclaims/{spec['pvcName']}"
    while True:
        cr = request(supervisor, "GET", url)
        if (cr["metadata"]["uid"] != uid or cr["metadata"].get("deletionTimestamp") or
                any(cr["spec"].get(k) != v for k, v in spec.items())):
            raise Problem("The registration identity or requested disk changed")
        status = cr.get("status", {})
        if status.get("error"):
            raise Problem(f"CnsRegisterVolume controller: {status['error']}")
        if status.get("registered") is True:
            pvc = request(supervisor, "GET", pvc_url, optional=True)
            if pvc and pvc.get("status", {}).get("phase") == "Bound":
                pv_name = pvc["spec"]["volumeName"]
                pv = request(supervisor, "GET", "/api/v1/persistentvolumes/" + quote(pv_name, safe=""))
                claim = pvc["metadata"]
                csi = pv["spec"].get("csi", {})
                ref = pv["spec"].get("claimRef", {})
                if (claim.get("deletionTimestamp") or pv["metadata"].get("deletionTimestamp") or
                        any(ref.get(k) != claim[k] for k in ("uid", "name", "namespace")) or
                        csi.get("driver") != DRIVER or csi.get("volumeHandle") != spec["volumeID"]):
                    raise Problem("The Supervisor PVC and PV do not identify the new fixture disk")
                if pv.get("status", {}).get("phase") == "Bound":
                    return {"registrationUID": uid, "pvc": claim["name"], "pvcUID": claim["uid"],
                            "pv": pv_name, "pvUID": pv["metadata"]["uid"], "fcd": spec["volumeID"]}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Problem("Timed out waiting for a registered, bound Supervisor storage chain")
        time.sleep(min(2, remaining))


def registration(supervisor, args, discovery):
    check_create(supervisor, args.namespace)
    name = "sso-probe-" + uuid.uuid4().hex
    url = f"/apis/{REGISTER_API}/namespaces/{args.namespace}/cnsregistervolumes"
    pvc_url = f"/api/v1/namespaces/{args.namespace}/persistentvolumeclaims/{name}"
    for path in (url + "/" + name, pvc_url):
        if request(supervisor, "GET", path, optional=True) is not None:
            raise Problem(f"Generated probe name is already in use: {name}")

    if args.register:
        evidence = Path(args.evidence_dir)
        evidence.mkdir(mode=0o700, exist_ok=False)
        write_json(evidence / "route.json", {"name": name, "discovery": discovery})
        print(f"Fixture and registration evidence: {evidence.resolve()}", file=sys.stderr, flush=True)
        disk = create_disk(args.vcenter, args.datastore, args.storage_policy, name, evidence,
                           args.supervisor, args.namespace)
        if not UUID.fullmatch(disk):
            raise Problem("Fixture creation did not return an FCD UUID")
    else:
        # A standalone server dry-run tests admission only; it never allocates a disk.
        disk = str(uuid.uuid4())
    manifest = {"apiVersion": REGISTER_API, "kind": "CnsRegisterVolume",
                "metadata": {"name": name, "namespace": args.namespace},
                "spec": {"volumeID": disk, "pvcName": name, "accessMode": "ReadWriteOnce"}}
    if args.register:
        write_json(evidence / "request.json", manifest)
    request(supervisor, "POST", url + "?dryRun=All", manifest)
    if not args.register:
        return {"dryRun": "admitted", "persisted": False, "diskAllocated": False}

    # Use create once. A lost response or interruption leaves the named objects for inspection.
    if request(supervisor, "GET", pvc_url, optional=True) is not None:
        raise Problem("The generated Supervisor PVC name was taken before registration")
    created = request(supervisor, "POST", url, manifest)
    uid = created["metadata"]["uid"]
    write_json(evidence / "created.json", {"name": name, "uid": uid, "fcd": disk})
    result = verify(supervisor, url + "/" + name, manifest, uid, args.timeout)
    write_json(evidence / "verified.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_auth_arguments(parser)
    parser.add_argument("--namespace", required=True, help="hosting vSphere Namespace")
    parser.add_argument("--cluster", help="VKS Cluster name; defaults to the sole cluster in the namespace")
    parser.add_argument("--target-namespace", default="default", help="VKS application namespace to inspect")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="send a server dry-run using a synthetic disk UUID")
    mode.add_argument("--register", action="store_true", help="create and register one new, empty fixture FCD")
    parser.add_argument("--vcenter", help="vCenter for new fixture creation")
    parser.add_argument("--datastore", help="absolute datastore inventory path for the fixture")
    parser.add_argument("--storage-policy", help="namespace-assigned storage policy UUID for the fixture")
    parser.add_argument("--evidence-dir", help="new private directory to record the disk and object identities")
    parser.add_argument("--timeout", type=int, default=180, help="registration wait in seconds (1 through 900)")
    args = parser.parse_args(argv)
    if not all(NAMESPACE.fullmatch(n) for n in (args.namespace, args.target_namespace)):
        parser.error("namespace names must be Kubernetes DNS labels")
    if args.cluster and (len(args.cluster) > 253 or not DNS_SUBDOMAIN.fullmatch(args.cluster)):
        parser.error("invalid VKS cluster name")
    if not 1 <= args.timeout <= 900:
        parser.error("--timeout must be between 1 and 900 seconds")
    fixture = (args.vcenter, args.datastore, args.storage_policy, args.evidence_dir)
    if args.register and not all(fixture):
        parser.error("--register requires --vcenter, --datastore, --storage-policy and --evidence-dir")
    if not args.register and any(fixture):
        parser.error("fixture settings require --register")
    try:
        supervisor, result = discover(OperatorSession(args), args)
        print(json.dumps({"discovery": result}), flush=True)
        if args.dry_run or args.register:
            print(json.dumps({"registration": registration(supervisor, args, result)}))
    except (Problem, RuntimeError, OSError, ValueError, KeyError) as exc:
        print(f"Probe stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
