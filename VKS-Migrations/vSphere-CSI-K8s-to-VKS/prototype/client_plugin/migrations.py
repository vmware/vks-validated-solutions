"""Use the existing storage cutover and Velero worker with a paired operator."""

import json
import os
from pathlib import Path
import stat
import tempfile

from console.connections import Connections
from console.kube import Problem
from console.server import Worker


def cli_config(directory, name, server, ca, token):
    """Adapt an issued user session for kubectl, the Go verifier and the Bash script."""
    cluster = {"server": server}
    if ca:
        cluster["certificate-authority"] = str(Path(ca).resolve(strict=True))
    config = {"apiVersion": "v1", "kind": "Config", "current-context": name,
              "clusters": [{"name": name, "cluster": cluster}],
              "contexts": [{"name": name, "context": {"cluster": name, "user": "operator"}}],
              "users": [{"name": "operator", "user": {"token": token}}]}
    path = Path(directory) / (name + ".json")
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
        json.dump(config, out)
    return {"kubeconfig": str(path), "context": name}


def require_permission(cluster, verb, group, resource, namespace=""):
    attrs = {"verb": verb, "group": group, "resource": resource}
    if namespace:
        attrs["namespace"] = namespace
    result = cluster.create({"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
                             "spec": {"resourceAttributes": attrs}})
    if result.get("status", {}).get("allowed") is not True:
        raise Problem(f"The signed-in user cannot {verb} {resource} in {namespace or 'cluster scope'}")


def private_journal(state_dir):
    """Re-establish journal privacy after CSI reapplies the Pod's fsGroup on mount."""
    state = Path(state_dir)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(state, flags)
    try:
        try:
            os.mkdir("migrations", mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
        # Pin the directory itself before checking ownership and changing permissions.
        journal = os.open("migrations", flags, dir_fd=parent)
        try:
            metadata = os.fstat(journal)
            if metadata.st_uid != os.geteuid():
                raise PermissionError("The migration journal must be owned by the plug-in user")
            if stat.S_IMODE(metadata.st_mode) != 0o700:
                os.fchmod(journal, 0o700)
        finally:
            os.close(journal)
    finally:
        os.close(parent)
    return state / "migrations"


class MigrationService:
    def __init__(self, config, state_dir):
        if not isinstance(config.get("sources"), dict) or not config["sources"]:
            raise ValueError("Configure at least one source for workload migration")
        self.config = config
        # All operators share the existing exclusive worker lock and durable
        # journal. Destination credentials are scoped separately per request.
        self.worker = Worker(None, private_journal(state_dir))

    def connections(self, route, scratch, supervisor_token, guest_token):
        if not route.get("storageClass"):
            raise Problem("Configure a Supervisor storageClass on this migration route")
        supervisor = cli_config(scratch, "supervisor", route.get("supervisorAPI") or route["supervisor"],
                                route.get("supervisorCA"), supervisor_token)
        guest = cli_config(scratch, "vks", route["guestAPI"], route.get("guestCA"), guest_token)
        supervisor["namespace"] = route["hostingNamespace"]
        guest.update(velero=route.get("veleroNamespace", "velero"), location=route.get("backupLocation", "default"))
        target = {"supervisor": supervisor, "vks": guest, "supervisorStorageClass": route["storageClass"]}
        # Verification runs inside the service Pod using the same paired sessions.
        # The durable run journal never stores the short-lived CLI configurations.
        settings = {**self.config, "destinations": {route["id"]: target}, "handoffMode": "local"}
        settings.setdefault("controllerBinary", "/usr/local/bin/fcd-handoff")
        return Connections(settings)

    def handle(self, action, data, route, user, supervisor_token, guest_token):
        if action == "runs":
            runs = [r for r in self.worker.history() if r.get("route", {}).get("destination") == route["id"]]
            return {"runs": runs}
        # Inside the Supervisor Service TMPDIR uses a memory-backed emptyDir.
        # An active asynchronous cutover keeps its private files until it ends.
        scratch = tempfile.TemporaryDirectory(prefix="vks-worker-")
        transferred = False
        try:
            connections = self.connections(route, scratch.name, supervisor_token, guest_token)
            if action == "choices":
                choices = connections.choices()
                dest = choices["destinations"][0]
                return {"sources": choices["sources"], "namespaces": dest["namespaces"], "notices": dest["notices"]}
            if action == "activate":
                run = data.get("id")
                path = self.worker.path(run)
                if not path.is_file():
                    raise Problem("Unknown migration run")
                plan = json.loads(path.read_text())
                if plan.get("route", {}).get("destination") != route["id"]:
                    raise Problem("This run belongs to a different enrolled route")
                result = self.worker.activate(run, {"signedOff": data.get("confirmed")}, connections=connections,
                                              actor=user, on_finish=scratch.cleanup)
                transferred = True
                return result
            selected = {"source": data.get("source"), "sourceNamespace": data.get("sourceNamespace"),
                        "destination": route["id"], "destinationNamespace": data.get("namespace")}
            if action == "scan":
                return self.worker.inventory(selected, connections=connections)
            if action != "start":
                raise Problem("Unknown migration action")

            _, settings = connections.resolve(selected)
            target = settings.destination
            # Test destination write authority before quiescing the source. The
            # worker also rechecks actual admission, identity and detachment.
            require_permission(target, "create", "", "persistentvolumes")
            require_permission(target, "create", "", "persistentvolumeclaims", target.namespace)
            require_permission(target, "create", "velero.io", "restores", target.velero)
            require_permission(target, "patch", "apps", "deployments", target.namespace)
            result = self.worker.start({**data, "route": selected}, connections=connections,
                                       actor=user, on_finish=scratch.cleanup)
            transferred = True
            return result
        finally:
            if not transferred:
                scratch.cleanup()
