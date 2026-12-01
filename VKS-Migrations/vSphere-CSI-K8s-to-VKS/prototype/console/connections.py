"""Trusted kubeconfig profiles and the live choices offered to the operator."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
import re

from .kube import Cluster, DRIVER, NAMESPACE, Problem, Settings, command, direct_fcd, rwo_filesystem


@dataclass(frozen=True)
class Destination:
    vks: Cluster
    supervisor: Cluster
    policy: str


def connection(config, *, namespace_required=False):
    values = dict(config)
    if not values.get("kubeconfig") or not values.get("context"):
        raise ValueError("Each connection needs an explicit kubeconfig and context")
    values["kubeconfig"] = str(Path(values["kubeconfig"]).expanduser().resolve())
    cluster = Cluster(**values)
    if (namespace_required or cluster.namespace) and not NAMESPACE.fullmatch(cluster.namespace):
        raise ValueError(f"Configure a Kubernetes namespace for {cluster.context}")
    return cluster


class Connections:
    def __init__(self, data):
        self.mode = data.get("handoffMode", "local")
        if self.mode not in ("local", "supervisor"):
            raise ValueError("Choose local or supervisor handoff mode")
        self.verifier = str(Path(data["controllerBinary"]).expanduser().resolve(strict=True))
        self.reader_image = data.get("readerImage", "busybox:1.37")
        self.sample_reader_image = data.get("sampleReaderImage", "python:3.12-alpine")

        # Older configurations supply one complete route. Keep its namespaces
        # as initial selections and defaults for clients that omit the route.
        self.legacy = "sources" not in data and "destinations" not in data
        if self.legacy:
            sources = {"source": data["source"]}
            targets = {"destination": {"vks": data["destination"], "supervisor": data["supervisor"],
                                       "supervisorStorageClass": data["supervisorStorageClass"]}}
        else:
            sources, targets = data["sources"], data["destinations"]
        if not sources or not targets:
            raise ValueError("Configure at least one source and one destination")
        for key in (*sources, *targets):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,62}", key):
                raise ValueError("Use short alphanumeric connection names with dots, underscores or hyphens")
        self.sources = {}
        self.source_files = {}
        for key, cfg in sources.items():
            if self.legacy or "context" in cfg:
                self.sources[key] = connection(cfg)
            elif cfg.get("kubeconfig"):
                self.source_files[key] = cfg
            else:
                raise ValueError(f"Configure a source kubeconfig for {key}")
        self.destinations = {}
        for key, cfg in targets.items():
            if not cfg.get("supervisorStorageClass"):
                raise ValueError(f"Configure a Supervisor storage class for {key}")
            self.destinations[key] = Destination(
                connection(cfg["vks"], namespace_required=self.mode == "supervisor"),
                connection(cfg["supervisor"], namespace_required=True), cfg["supervisorStorageClass"])

    def file_sources(self, key):
        cfg = self.source_files[key]
        path = str(Path(cfg["kubeconfig"]).expanduser().resolve())
        output = command(["kubectl", "--kubeconfig", path, "config", "get-contexts", "-o", "name"])
        targets = {(c.kubeconfig, c.context) for d in self.destinations.values() for c in (d.vks, d.supervisor)}
        return {key + "@" + name: connection(dict(cfg, context=name)) for name in output.splitlines()
                if name and (path, name) not in targets}

    def all_sources(self):
        sources = dict(self.sources)
        unavailable = []
        for key in self.source_files:
            try:
                found = self.file_sources(key)
                if not found:
                    raise Problem("This kubeconfig contains no source contexts.")
                sources.update(found)
            except Problem as exc:
                unavailable.append({"id": key, "context": key, "preferred": "", "namespaces": [], "notices": [str(exc)]})
        return sources, unavailable

    def resolve(self, route):
        # A browser sends only profile keys and namespace names. Connection
        # paths, credentials, the hosting namespace and storage policy stay here.
        if route is None and self.legacy:
            route = {"source": "source", "sourceNamespace": self.sources["source"].namespace,
                     "destination": "destination",
                     "destinationNamespace": self.destinations["destination"].vks.namespace}
        keys = {"source", "sourceNamespace", "destination", "destinationNamespace"}
        if not isinstance(route, dict) or set(route) != keys or not all(isinstance(v, str) for v in route.values()):
            raise Problem("Select a source, a VKS destination and both application namespaces")
        source = self.sources.get(route["source"])
        if source is None:
            group, separator, _ = route["source"].partition("@")
            if separator and group in self.source_files:
                # Re-read the trusted context list so a removed entry cannot be used for approval.
                source = self.file_sources(group).get(route["source"])
        target = self.destinations.get(route["destination"])
        if not source or not target:
            raise Problem("The selected connection is unavailable in this configuration")
        src_ns, dst_ns = route["sourceNamespace"], route["destinationNamespace"]
        if not NAMESPACE.fullmatch(src_ns) or not NAMESPACE.fullmatch(dst_ns):
            raise Problem("Select valid Kubernetes namespace names")
        if self.mode == "supervisor" and dst_ns != target.vks.namespace:
            raise Problem("Select the VKS namespace watched by this destination's Supervisor controller")
        return route, Settings(source.in_namespace(src_ns), target.supervisor, target.vks.in_namespace(dst_ns),
                               target.policy, self.verifier, self.mode, self.reader_image, self.sample_reader_image)

    def choices(self):
        # One unavailable lab must not hide another. kubectl bounds each API
        # request and the pool limits concurrent probes across all profiles.
        registered, unavailable = self.all_sources()
        with ThreadPoolExecutor(max_workers=4) as pool:
            sources = [pool.submit(source_choice, key, src) for key, src in registered.items()]
            targets = [pool.submit(destination_choice, key, dst, self.mode) for key, dst in self.destinations.items()]
            return {"sources": [task.result() for task in sources] + unavailable,
                    "destinations": [task.result() for task in targets]}

    def historical_route(self, spec, ids):
        def matches(cluster, role):
            try:
                return cluster.get("namespace", "kube-system")["metadata"]["uid"] == ids[role]
            except Problem:
                return False
        registered, _ = self.all_sources()
        sources = [key for key, cluster in registered.items() if matches(cluster, "source")]
        targets = [key for key, target in self.destinations.items()
                   if target.supervisor.namespace == spec["supervisor"]["namespace"] and
                   (self.mode != "supervisor" or target.vks.namespace == spec["destination"]["namespace"]) and
                   matches(target.vks, "destination") and matches(target.supervisor, "supervisor")]
        if len(sources) != 1 or len(targets) != 1:
            raise Problem("The historical run needs one reachable profile matching each recorded cluster identity")
        return {"source": sources[0], "sourceNamespace": spec["sourceNamespace"],
                "destination": targets[0], "destinationNamespace": spec["destination"]["namespace"]}


def source_volumes(cluster, notices):
    try:
        return cluster.items("pv")
    except Problem as exc:
        if not cluster.namespace or "forbidden" not in str(exc).lower():
            raise
    # A namespace-scoped operator may be able to get referenced PVs without
    # permission to list every PV in the cluster.
    notices.append(f"PV listing is restricted. Showing claims in {cluster.namespace}.")
    names = {p["spec"]["volumeName"] for p in cluster.items("pvc", cluster.namespace) if p["spec"].get("volumeName")}
    return [cluster.get("pv", name) for name in sorted(names)]


def source_choice(key, cluster):
    result = {"id": key, "label": key.partition("@")[0], "context": cluster.context,
              "preferred": cluster.namespace, "namespaces": [], "notices": []}
    try:
        try:
            driver = cluster.get("csidriver.storage.k8s.io", DRIVER, optional=True)
            if not driver or driver["metadata"].get("deletionTimestamp"):
                result["notices"].append(f"This cluster has no active {DRIVER} registration.")
                return result
        except Problem as exc:
            if "forbidden" not in str(exc).lower():
                raise
            result["notices"].append("Driver registration is restricted. Candidate PVs identify their CSI driver.")
        counts = Counter()
        for pv in source_volumes(cluster, result["notices"]):
            spec = pv["spec"]
            ref = spec.get("claimRef", {})
            if (pv.get("status", {}).get("phase") == "Bound" and not pv["metadata"].get("deletionTimestamp")
                    and direct_fcd(spec) and rwo_filesystem(spec)
                    and ref.get("namespace") and ref.get("name") and ref.get("uid")):
                counts[ref["namespace"]] += 1
        result["namespaces"] = [{"name": ns, "volumes": counts[ns]} for ns in sorted(counts)]
        if not counts:
            result["notices"].append("No bound ReadWriteOnce filesystem PVs with a direct vSphere FCD were found.")
    except Problem as exc:
        result["notices"].append(str(exc))
    return result


def destination_choice(key, target, mode):
    cluster = target.vks
    result = {"id": key, "context": cluster.context, "preferred": cluster.namespace, "namespaces": [],
              "supervisorContext": target.supervisor.context, "hosting": target.supervisor.namespace, "notices": []}
    try:
        if mode == "supervisor":
            # The installed handoff controller is scoped to one VKS namespace.
            namespaces = [cluster.get("namespace", cluster.namespace)]
        else:
            try:
                namespaces = cluster.items("namespace")
            except Problem as exc:
                if not cluster.namespace or "forbidden" not in str(exc).lower():
                    raise
                result["notices"].append("Namespace listing is restricted. Showing the configured namespace.")
                namespaces = [cluster.get("namespace", cluster.namespace)]
        result["namespaces"] = sorted(n["metadata"]["name"] for n in namespaces
                                      if n.get("status", {}).get("phase") == "Active"
                                      and not n["metadata"].get("deletionTimestamp"))
        if not result["namespaces"]:
            result["notices"].append("No active destination namespaces were found.")
    except Problem as exc:
        result["notices"].append(str(exc))
    return result
