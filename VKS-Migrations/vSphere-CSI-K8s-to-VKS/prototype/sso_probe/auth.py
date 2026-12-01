"""Short-lived, user-scoped Kubernetes clients for the SSO lab probe."""

import base64
import getpass
import http.client
import json
import os
import ssl
from urllib.parse import urlsplit


class AuthError(RuntimeError):
    """An error that can be shown without exposing authentication data."""


def origin(url):
    """Accept an HTTPS authority only. Credentials and API paths belong elsewhere."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        raise AuthError("Invalid host or port in the configured API URL") from None
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or port == 0 or any(ch.isspace() for ch in url)):
        raise AuthError("Expected an HTTPS server URL with only a host and optional port")
    return parsed.hostname, port or 443


def tls_context(cafile=None, issued_ca=None):
    context = ssl.create_default_context(cafile=cafile)
    if issued_ca:
        # WCP versions can return PEM text or a base64-encoded guest certificate.
        try:
            if not isinstance(issued_ca, str):
                raise ValueError("Invalid PEM data type")
            pem = issued_ca.strip()
            if not pem.startswith("-----BEGIN CERTIFICATE-----"):
                raw = base64.b64decode(pem, validate=True)
                pem = raw.decode("ascii") if raw.startswith(b"-----BEGIN") else raw
            context.load_verify_locations(cadata=pem)
        except (ValueError, UnicodeError, ssl.SSLError) as exc:
            raise AuthError("Supervisor returned an invalid guest CA") from exc
    # A vCenter-attested Supervisor leaf can itself be the configured trust anchor.
    if cafile or issued_ca:
        context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


class ApiClient:
    def __init__(self, address, context, authorization):
        self.address = address
        self.context = context
        self._authorization = authorization

    def bearer_token(self):
        """Return a cluster token for explicit delegation to the enrolled service."""
        kind, _, token = self._authorization.partition(" ")
        if kind != "Bearer" or not token:
            raise AuthError("Only issued Kubernetes bearer tokens can be paired")
        return token

    def request(self, method, path, body=None):
        if not path.startswith("/") or path.startswith("//") or "#" in path:
            raise AuthError("Expected an API path on the selected server")
        # HTTPSConnection sends to this origin only and never follows redirects.
        conn = http.client.HTTPSConnection(*self.address, context=self.context, timeout=30)
        try:
            headers = {"Authorization": self._authorization, "Accept": "application/json"}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=headers)
            reply = conn.getresponse()
            if 300 <= reply.status < 400:
                raise AuthError("The selected API server returned an unexpected redirect")
            limit = 16 * 1024 * 1024
            raw = reply.read(limit + 1)
            if len(raw) > limit:
                raise AuthError("API response exceeded the probe size limit")
            # WCP can label even a successful JSON login response as text/html.
            try:
                result = json.loads(raw) if raw else {}
            except (ValueError, UnicodeError):
                if 200 <= reply.status < 300:
                    raise AuthError("The selected API server returned an invalid JSON response") from None
                result = {}
            if not isinstance(result, dict):
                raise AuthError("The selected API server returned an unexpected response")
            return reply.status, result
        finally:
            conn.close()


def add_auth_arguments(parser):
    parser.add_argument("--supervisor", required=True, help="HTTPS URL of the Supervisor login endpoint")
    parser.add_argument("--supervisor-ca", help="Trusted PEM CA bundle or vCenter-attested Supervisor certificate")
    parser.add_argument("--supervisor-api", help="Supervisor Kubernetes API URL (defaults to the Supervisor login URL)")
    parser.add_argument("--sso-user", help="vCenter SSO user; prompt for the password or read VKS_PROBE_SSO_PASSWORD")
    parser.add_argument("--guest-api", help="Expected VKS HTTPS API URL; required for a supplied guest bearer token")
    parser.add_argument("--guest-ca", help="Trusted VKS CA bundle (WCP supplies the guest CA during SSO login)")


class OperatorSession:
    """Use one SSO identity or two already-issued API-specific tokens, all in memory."""

    def __init__(self, args):
        self._login = origin(args.supervisor)
        self._supervisor = origin(args.supervisor_api) if args.supervisor_api else self._login
        if self._supervisor[0] != self._login[0]:
            raise AuthError("Supervisor Kubernetes API must use the configured Supervisor host")
        self._guest = origin(args.guest_api) if args.guest_api else None
        self._tls = tls_context(args.supervisor_ca)
        self._guest_ca = args.guest_ca
        self._supervisor_token = os.environ.get("VKS_PROBE_SUPERVISOR_TOKEN")
        self._guest_token = os.environ.get("VKS_PROBE_GUEST_TOKEN")
        self._wcp = None
        if args.sso_user:
            if self._supervisor_token or self._guest_token:
                raise AuthError("Choose one credential mode: --sso-user or supplied API tokens")
            password = os.environ.get("VKS_PROBE_SSO_PASSWORD") or getpass.getpass("vCenter SSO password: ")
            value = base64.b64encode(f"{args.sso_user}:{password}".encode()).decode("ascii")
            self._wcp = ApiClient(self._login, self._tls, "Basic " + value)
        elif not self._supervisor_token:
            raise AuthError("Supply --sso-user or VKS_PROBE_SUPERVISOR_TOKEN")
        elif self._guest_token and not self._guest:
            raise AuthError("A supplied VKS_PROBE_GUEST_TOKEN requires a pinned --guest-api URL")

    def _login_to_wcp(self, body=None):
        status, response = self._wcp.request("POST", "/wcp/login", body)
        if status != 200 or not isinstance(response.get("session_id"), str) or not response["session_id"]:
            raise AuthError(f"Supervisor SSO login failed (HTTP {status})")
        return response

    def supervisor_client(self):
        token = self._login_to_wcp()["session_id"] if self._wcp else self._supervisor_token
        return ApiClient(self._supervisor, self._tls, "Bearer " + token)

    def guest_client(self, namespace, cluster_name, guest_endpoint):
        selected = origin(guest_endpoint)
        if self._guest and selected != self._guest:
            raise AuthError("Discovered guest API differs from the configured --guest-api")
        if selected in (self._login, self._supervisor):
            raise AuthError("The Supervisor and guest must have different API endpoints")
        if not self._wcp:
            if not self._guest_token:
                raise AuthError("Supply VKS_PROBE_GUEST_TOKEN and --guest-api to access the selected VKS cluster")
            return ApiClient(selected, tls_context(self._guest_ca), "Bearer " + self._guest_token)

        # The password stays at the Supervisor. WCP authenticates this user for
        # the named guest and returns the guest's endpoint, certificate and token.
        response = self._login_to_wcp({"guest_cluster_name": cluster_name, "guest_cluster_namespace": namespace})
        server = response.get("guest_cluster_server")
        if not isinstance(server, str) or not server:
            raise AuthError("Supervisor SSO login did not return a guest endpoint")
        url = server if "://" in server else "https://" + server
        host, port = origin(url)
        if host != selected[0] or (urlsplit(url).port is not None and port != selected[1]):
            raise AuthError("Supervisor SSO and Cluster API disagree on the selected guest endpoint")
        guest_ca = response.get("guest_cluster_ca")
        return ApiClient(selected, tls_context(self._guest_ca, guest_ca), "Bearer " + response["session_id"])
