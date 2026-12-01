"""Pair a verified vSphere session with the same operator's two Kubernetes sessions."""

from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path
import re
import secrets
import threading
import time
from types import SimpleNamespace

from console.kube import NAMESPACE
from sso_probe import probe
from sso_probe.auth import ApiClient, AuthError, origin, tls_context
from .vcenter import APIError, VCenter


PAIR_SECONDS = 180
SESSION_SECONDS = 900
MAX_SESSIONS = 256


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def credential(value):
    return isinstance(value, str) and 0 < len(value) <= 32768 and value.isascii() and all(32 < ord(c) < 127 for c in value)


def workstation_pairing(config):
    """Public connection details placed in the signed-in operator's pairing command."""
    if not isinstance(config, dict) or set(config) - {"pluginURL", "pluginCA", "supervisorCA"}:
        raise ValueError("pairing must contain pluginURL and optional pluginCA and supervisorCA paths")
    url = config.get("pluginURL")
    # Accept a DNS name or IP literal and an optional port. In particular, a
    # URL copied to a workstation must never contain a shell variable or userinfo.
    if not isinstance(url, str) or not re.fullmatch(r"https://(?:[a-z0-9.-]+|\[[a-f0-9:.]+\])(?::[0-9]+)?/?",
                                                     url, re.IGNORECASE | re.ASCII):
        raise ValueError("pairing.pluginURL must be the public HTTPS origin of the plug-in")
    try:
        host, _ = origin(url)
    except AuthError as exc:
        raise ValueError("Invalid pairing.pluginURL") from exc
    if ":" not in host and not probe.DNS_SUBDOMAIN.fullmatch(host.removesuffix(".")):
        raise ValueError("Invalid hostname in pairing.pluginURL")
    result = {"pluginURL": url.removesuffix("/")}
    for key in ("pluginCA", "supervisorCA"):
        if key in config:
            path = config[key]
            if not isinstance(path, str) or not path.strip() or not path.isprintable() or path.startswith("-"):
                raise ValueError(f"pairing.{key} must name a CA file on the operator's workstation")
            # The workstation resolves these paths, including ~/ in an operator's home.
            result[key] = path
    return result


class UserClusters:
    def __init__(self, route, supervisor_token, guest_token):
        self.route = route
        self.supervisor_token = supervisor_token
        self.guest_token = guest_token
        self.guest_address = origin(route["guestAPI"]) if route.get("guestAPI") else None
        self.supervisor = ApiClient(origin(route["supervisor"]), tls_context(route.get("supervisorCA")),
                                    "Bearer " + supervisor_token)

    def supervisor_client(self):
        return self.supervisor

    def guest_client(self, namespace, cluster, endpoint):
        route = self.route
        if (namespace, cluster) != (route["hostingNamespace"], route["cluster"]):
            raise APIError(409, "The selected VKS route changed.")
        address = origin(endpoint)
        if address == self.supervisor.address or (self.guest_address and address != self.guest_address):
            raise APIError(409, "The VKS endpoint differs from the enrolled destination.")
        # A CAPI route initially enrolled by name and cluster CA is origin-pinned
        # on first use. A later endpoint change requires a fresh pairing.
        self.guest_address = address
        return ApiClient(address, tls_context(route.get("guestCA")), "Bearer " + self.guest_token)


@dataclass
class Browser:
    user: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    expires: float = 0
    exchange: bytes = b""
    exchange_deadline: float = 0
    route: str = ""
    clusters: UserClusters | None = None
    identities: tuple = ()
    review: str = ""
    discovery: dict | None = None

    def clear(self):
        self.exchange = b""
        self.route = ""
        self.clusters = None
        self.identities = ()
        self.review = ""
        self.discovery = None


class Plugin:
    def __init__(self, settings, state_dir):
        self.settings = settings
        self.state = Path(state_dir)
        self.routes = {}
        self.vcenter = VCenter(settings)
        origin(settings["supervisor"])
        self.pairing = workstation_pairing(settings["pairing"]) if "pairing" in settings else None
        self.operator_groups = {probe.principal("administrators@" + settings["ssoDomain"])}
        for extra in settings.get("operatorGroups", []):
            name = probe.principal(extra)
            if not all(name.partition("@")[::2]) or name.count("@") != 1:
                raise ValueError("Additional operator groups must be domain-qualified.")
            self.operator_groups.add(name)
        self.browsers = {}
        self.lock = threading.Lock()
        self.migrations = None
        if settings.get("migration"):
            from .migrations import MigrationService
            self.migrations = MigrationService(settings["migration"], self.state)
        for route in settings["routes"]:
            key = route["id"]
            if not isinstance(key, str) or not key or key in self.routes:
                raise ValueError("Routes must have unique nonempty IDs.")
            if not NAMESPACE.fullmatch(route["hostingNamespace"]) or not probe.DNS_SUBDOMAIN.fullmatch(route["cluster"]):
                raise ValueError("Invalid hosting namespace or VKS cluster name.")
            if route.get("guestAPI"):
                origin(route["guestAPI"])
            elif not route.get("guestCA"):
                raise ValueError("Enroll the VKS public CA or pin its system-trusted guestAPI origin.")
            self.routes[key] = {**route, "supervisor": settings["supervisor"], "supervisorAPI": settings["supervisor"],
                                "supervisorCA": settings.get("supervisorCA")}

    def reap(self):
        now = time.monotonic()
        with self.lock:
            for key, entry in list(self.browsers.items()):
                if entry.expires <= now and entry.lock.acquire(blocking=False):
                    try:
                        entry.clear()
                        del self.browsers[key]
                    finally:
                        entry.lock.release()

    def browser(self, psid):
        if not credential(psid):
            raise APIError(401, "Open the extension in an authenticated vSphere Client session.")
        user = self.vcenter.identity(psid)
        key = digest(psid)
        self.reap()
        with self.lock:
            browser = self.browsers.get(key)
            if browser is None:
                if len(self.browsers) >= MAX_SESSIONS:
                    raise APIError(503, "All interactive sessions are in use. Try again after a session expires.")
                browser = Browser(user=user, expires=time.monotonic() + SESSION_SECONDS)
                self.browsers[key] = browser
            if browser.user != user:
                raise APIError(401, "The vSphere Client user changed. Reopen the extension.")
            return browser

    def fixture_enabled(self, route):
        return bool(route.get("datastore") and route.get("storagePolicy")
                    and os.environ.get("GOVC_USERNAME") and os.environ.get("GOVC_PASSWORD"))

    def start_pair(self, browser, route_id):
        route = self.routes.get(route_id) if isinstance(route_id, str) else None
        if route is None:
            raise APIError(400, "Select an enrolled route.")
        browser.clear()
        code = secrets.token_urlsafe(24)
        browser.route = route_id
        browser.exchange = digest(code)
        browser.exchange_deadline = time.monotonic() + PAIR_SECONDS
        browser.expires = time.monotonic() + SESSION_SECONDS
        result = {"code": code, "expiresIn": PAIR_SECONDS,
                  "route": {k: route[k] for k in ("id", "supervisor", "hostingNamespace", "cluster")}}
        if self.pairing is not None:
            result["pairing"] = self.pairing
        return result

    def authorization(self, user, clusters):
        # All security decisions use the two API servers' answers. No K8s groups
        # or endpoint addresses supplied by the browser or pairing CLI are trusted.
        route = clusters.route
        sup = clusters.supervisor_client()
        review = {"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"}
        info = self.kube_user(sup, review, user)
        if self.operator_groups.isdisjoint(probe.principal(g) for g in info.get("groups", [])):
            raise APIError(403, "The Supervisor identity lacks membership in SSO Administrators or an enrolled operator group.")
        _, _, endpoint = probe.choose_cluster(sup, route["hostingNamespace"], route["cluster"])
        guest = clusters.guest_client(route["hostingNamespace"], route["cluster"], endpoint)
        self.kube_user(guest, review, user)
        path = "/api/v1/namespaces/kube-system"
        uids = tuple(probe.request(c, "GET", path)["metadata"]["uid"] for c in (sup, guest))
        if not all(uids) or uids[0] == uids[1]:
            raise APIError(409, "Expected distinct Supervisor and VKS clusters.")
        return endpoint, uids

    @staticmethod
    def kube_user(client, review, user):
        status, response = client.request("POST", "/apis/authentication.k8s.io/v1/selfsubjectreviews", review)
        if status not in (200, 201):
            raise APIError(403, "Kubernetes rejected the operator session.")
        info = response.get("status", {}).get("userInfo", {})
        name = info.get("username", "")
        if not name.lower().startswith("sso:") or probe.principal(name) != probe.principal(user):
            raise APIError(403, "The Kubernetes session belongs to a different identity.")
        return info

    def complete_pair(self, data):
        code = data.get("code")
        if not credential(code):
            raise APIError(403, "The pairing code is invalid or expired.")
        target = digest(code)
        self.reap()
        with self.lock:
            # At most MAX_SESSIONS entries. Only digests are retained.
            entry = next((b for b in self.browsers.values() if secrets.compare_digest(b.exchange, target)), None)
        if entry is None:
            raise APIError(403, "The pairing code is invalid or expired.")
        with entry.lock:
            if not secrets.compare_digest(entry.exchange, target) or time.monotonic() >= entry.exchange_deadline:
                raise APIError(403, "The pairing code is invalid or expired.")
            entry.exchange = b""  # Consume before contacting either API, including on failure.
            sup, guest = data.get("supervisorToken"), data.get("guestToken")
            if not credential(sup) or not credential(guest):
                raise APIError(400, "Both issued operator credentials are required.")
            clusters = UserClusters(self.routes[entry.route], sup, guest)
            _, entry.identities = self.authorization(entry.user, clusters)
            entry.clusters = clusters
            entry.expires = time.monotonic() + SESSION_SECONDS
        return {"paired": True}

    def handle(self, path, psid, data):
        if path == "/api/pair/complete":
            return self.complete_pair(data)
        entry = self.browser(psid)
        with entry.lock:
            if entry.expires <= time.monotonic():
                entry.clear()
            if path == "/api/session":
                routes = [{k: r[k] for k in ("id", "hostingNamespace", "cluster")} for r in self.routes.values()]
                for r in routes:
                    r["registrationEnabled"] = self.fixture_enabled(self.routes[r["id"]])
                return {"user": entry.user, "routes": routes,
                        "pairedRoute": entry.route if entry.clusters else None,
                        "registrationEnabled": bool(entry.clusters and self.fixture_enabled(self.routes[entry.route])),
                        "migrationEnabled": self.migrations is not None}
            if path == "/api/pair/start":
                return self.start_pair(entry, data.get("route"))
            if path == "/api/disconnect":
                entry.clear()
                return {"disconnected": True}
            if entry.clusters is None:
                raise APIError(403, "Pair the operator sessions before accessing storage.")
            if path != "/api/register" and data.get("route") != entry.route:
                raise APIError(409, "Pair the selected route first.")
            route = self.routes[entry.route]
            endpoint, uids = self.authorization(entry.user, entry.clusters)
            if uids != entry.identities:
                entry.clear()
                raise APIError(409, "A destination cluster was replaced. Pair the route again.")
            if path == "/api/discover":
                entry.review = ""
                entry.discovery = None
                app_ns = data.get("namespace", "")
                if not isinstance(app_ns, str) or not NAMESPACE.fullmatch(app_ns):
                    raise APIError(400, "Select a valid VKS application namespace.")
                args = SimpleNamespace(namespace=route["hostingNamespace"], cluster=route["cluster"],
                                       target_namespace=app_ns, sso_user=entry.user)
                _, discovery = probe.discover(entry.clusters, args)
                entry.review = secrets.token_urlsafe(24)
                entry.discovery = discovery
                return {"discovery": discovery, "review": entry.review}
            if path == "/api/register":
                return self.register(entry, route, data)
            if path.startswith("/api/migrations/") and self.migrations:
                action = path.removeprefix("/api/migrations/")
                if action in ("choices", "scan", "start", "runs", "activate"):
                    return self.migrations.handle(action, data, {**route, "guestAPI": endpoint}, entry.user,
                                                  entry.clusters.supervisor_token, entry.clusters.guest_token)
            raise APIError(404, "Unknown API operation.")

    def register(self, entry, route, data):
        mode = data.get("mode")
        if mode not in ("register", "dry-run"):
            raise APIError(400, "Choose dry-run or register.")
        review = data.get("review")
        if not credential(review) or not entry.review or not secrets.compare_digest(entry.review, review):
            raise APIError(409, "Discover the destination again before registration.")
        commit = mode == "register"
        if commit and not self.fixture_enabled(route):
            raise APIError(403, "Blank-disk fixture allocation is disabled for this route.")
        if commit:
            # Consume before allocation so a double click or lost HTTP response
            # cannot provision two disks for the same reviewed operation.
            entry.review = ""
        receipt = self.state / ("registration-" + secrets.token_hex(16))
        args = SimpleNamespace(namespace=route["hostingNamespace"], register=commit, timeout=180,
                               evidence_dir=receipt, supervisor=route["supervisor"], vcenter=self.settings["vcenter"],
                               datastore=route.get("datastore"), storage_policy=route.get("storagePolicy"))
        result = probe.registration(entry.clusters.supervisor, args, entry.discovery)
        return {"registration": result}
