"""Provision one empty, unattached FCD for a registration test."""

import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote, urlsplit
from uuid import UUID


def _endpoint(value):
    endpoint = urlsplit(value if "://" in value else "https://" + value)
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.password is not None or endpoint.path not in ("", "/", "/sdk")
            or endpoint.query or endpoint.fragment):
        raise ValueError("Expected an HTTPS endpoint without embedded credentials.")
    return endpoint


def _govc_environment(vcenter):
    target = _endpoint(vcenter)
    configured = _endpoint(os.environ.get("GOVC_URL", ""))
    if (configured.hostname, configured.port or 443) != (target.hostname, target.port or 443):
        raise ValueError("GOVC_URL must identify the selected vCenter.")

    # Pass only settings the fixture needs. The parent can also hold Supervisor
    # and VKS bearer tokens, and govc has its own vCenter login.
    keys = ("PATH", "HOME", "SSL_CERT_FILE", "GOVC_USERNAME", "GOVC_PASSWORD",
            "GOVC_TLS_CA_CERTS", "GOVC_TLS_KNOWN_HOSTS")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    env.update(GOVC_URL="https://" + target.netloc + "/sdk",
               GOVC_INSECURE="false", GOVC_PERSIST_SESSION="false")
    return env


def _govc(env, *args):
    try:
        result = subprocess.run(["govc", *args], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        message = f"govc {args[0]} timed out after 90 seconds."
        if args[0] == "disk.create":
            message += " Check the unique disk name in disk-intent.json before any new allocation."
        raise RuntimeError(message) from None
    if result.returncode:
        detail = result.stderr.strip()
        if env.get("GOVC_PASSWORD"):
            detail = detail.replace(env["GOVC_PASSWORD"], "[redacted]")
        raise RuntimeError(f"govc {args[0]} failed: {detail[:500]}")
    return result.stdout.strip()


def _write_receipt(path, data):
    # 'x' prevents a retry from overwriting the record of an earlier request.
    with path.open("x", encoding="utf-8") as output:
        json.dump(data, output, indent=2)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())


def create_disk(vcenter, datastore, policy, run_name, evidence_dir, supervisor, namespace):
    """Return only the UUID issued by the create task and verified on its datastore."""
    if not re.fullmatch(r"sso-probe-[0-9a-f]{32}", run_name):
        raise ValueError("Expected a newly generated sso-probe disk name.")
    if (not datastore.startswith("/") or datastore.endswith("/")
            or any(c in datastore for c in "*?[]") or ".." in datastore.split("/")):
        raise ValueError("Supply the absolute inventory path of a single datastore.")
    policy = str(UUID(policy))
    env = _govc_environment(vcenter)

    # The Kubernetes login and the fixture login are independent. Verify that
    # both point at the same Supervisor before sending vCenter a create request.
    ns = json.loads(_govc(env, "namespace.info", "-json", namespace))
    cluster_path = "/api/vcenter/namespace-management/clusters/" + quote(ns["cluster"], safe="")
    cluster = json.loads(_govc(env, "session.login", "-r", "-X", "GET", cluster_path))
    endpoint = _endpoint(supervisor)
    advertised = _endpoint(cluster["api_server_cluster_endpoint"])
    names = {host.lower() for host in cluster.get("Master_DNS_names") or []}
    names.add(advertised.hostname)
    if endpoint.hostname not in names or (endpoint.port or 443) != (advertised.port or 443):
        raise ValueError("The namespace belongs to a different Supervisor endpoint.")
    if policy not in {item["policy"] for item in ns.get("storage_specs", [])}:
        raise ValueError("The storage policy is not assigned to the selected namespace.")

    ds_ref = _govc(env, "ls", "-i", datastore)
    if not re.fullmatch(r"Datastore:[^\s]+", ds_ref):
        raise ValueError("The inventory path must resolve to one datastore.")
    placement = json.loads(_govc(env, "storage.policy.info", "-s", "-json", policy))["policies"]
    if len(placement) != 1 or datastore.rsplit("/", 1)[-1] not in (placement[0].get("compatibleDatastores") or []):
        raise ValueError("The storage policy lists no matching datastore.")
    # A name-filtered query uses the global disk catalog. Adding -ds would cause
    # govc to enumerate the whole datastore and ignore the name filter.
    existing = json.loads(_govc(env, "disk.ls", "-json", "-q", "name.eq=" + run_name))
    if existing["objects"]:
        raise ValueError("A disk with this probe name already exists.")

    evidence_dir = Path(evidence_dir)
    intent = {"vcenter": env["GOVC_URL"], "supervisor": supervisor, "namespace": namespace,
              "diskName": run_name, "datastore": datastore, "datastoreRef": ds_ref,
              "policyId": policy, "capacityMiB": 1024}
    _write_receipt(evidence_dir / "disk-intent.json", intent)
    # Never retry create on a timeout. The intent records the unique name so an
    # operator can locate a task that succeeded but whose response was lost.
    disk_id = str(UUID(_govc(env, "disk.create", "-ds", datastore, "-profile", policy,
                             "-size", "1GiB", run_name)))
    _write_receipt(evidence_dir / "disk-created.json", {**intent, "fcdUUID": disk_id})
    objects = json.loads(_govc(env, "disk.ls", "-json", disk_id))["objects"]
    if not objects or len(objects) != 1:
        raise RuntimeError("The newly created FCD was not found on its datastore.")
    config = objects[0]["config"]
    backing = config["backing"]["datastore"]
    if (config["id"]["id"] != disk_id or config["name"] != run_name
            or config["capacityInMB"] != 1024 or config.get("consumerId")
            or ds_ref != backing["type"] + ":" + backing["value"]):
        raise RuntimeError("New FCD identity, capacity, datastore or attachment check failed.")
    return disk_id
