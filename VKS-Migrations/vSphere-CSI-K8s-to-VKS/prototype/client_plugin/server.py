"""HTTPS endpoint for the Supervisor-hosted remote vSphere Client plug-in."""

import argparse
import http.server
import json
import mimetypes
import os
import re
from pathlib import Path
import re
import ssl
import sys
from urllib.parse import urlsplit

from console.kube import Problem
from sso_probe.auth import AuthError
from .backend import Plugin
from .vcenter import APIError


WEB = Path(__file__).with_name("web")
MAX_BODY = 128 * 1024
SAFE_WEB_FILENAME = re.compile(r"^[A-Za-z0-9._-]+$")


class Handler(http.server.BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    @staticmethod
    def _safe_header_mime(value):
        if not isinstance(value, str) or not value:
            return "application/octet-stream"
        # Prevent header injection/response splitting.
        sanitized = value.replace("\r", "").replace("\n", "").strip()
        if not sanitized:
            return "application/octet-stream"
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in sanitized):
            return "application/octet-stream"
        # Conservative allowlist for media types and parameters.
        allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$&^_.+-/;=: \"")
        if any(ch not in allowed for ch in sanitized):
            return "application/octet-stream"
        return sanitized

    def send(self, status, data, mime, *, head=False):
        self.send_response(status)
        self.send_header("Content-Type", self._safe_header_mime(mime))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; "
                         "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def json(self, status, value, *, head=False):
        self.send(status, json.dumps(value, ensure_ascii=True).encode(), "application/json; charset=utf-8", head=head)

    def route(self, method):
        target = urlsplit(self.path)
        path = target.path
        if target.scheme or target.netloc or not path.startswith("/"):
            raise APIError(400, "Invalid request target.")
        if path == "/healthz" and method in ("GET", "HEAD"):
            return self.json(200, {"ready": True}, head=method == "HEAD")
        if not path.startswith("/api/"):
            if method not in ("GET", "HEAD"):
                raise APIError(405, "Method not allowed.")
            # Only the flat, packaged public files are reachable.
            filename = path[1:] or "index.html"
            if filename in ("", ".", ".."):
                raise APIError(404, "File not found.")
            safe_name = os.path.basename(filename)
            if safe_name != filename or safe_name.startswith(".") or not re.fullmatch(r"[A-Za-z0-9._-]+", safe_name):
                raise APIError(404, "File not found.")
            web_root = WEB.resolve()
            candidate = (WEB / safe_name).resolve()
            try:
                candidate.relative_to(web_root)
            except ValueError:
                raise APIError(404, "File not found.")
            if not candidate.is_file():
                raise APIError(404, "File not found.")
            mime = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            return self.send(200, candidate.read_bytes(), mime, head=method == "HEAD")
            safe_name = Path(filename).name
            if safe_name != filename or safe_name.startswith(".") or not SAFE_WEB_FILENAME.fullmatch(safe_name):
                raise APIError(404, "File not found.")
            candidate = WEB / safe_name
            try:
                web_root = WEB.resolve()
                resolved = candidate.resolve()
                resolved.relative_to(web_root)
            except (OSError, ValueError):
                raise APIError(404, "File not found.")
            if not resolved.is_file():
                raise APIError(404, "File not found.")
            mime = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            return self.send(200, resolved.read_bytes(), mime, head=method == "HEAD")
        if target.query or target.fragment:
            raise APIError(400, "API operations take parameters in their JSON body.")
        if path == "/api/session":
            if method != "GET":
                raise APIError(405, "Use GET for the session.")
            data = {}
        else:
            if method != "POST":
                raise APIError(405, "Use POST for this operation.")
            if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
                raise APIError(415, "Send an application/json body with Content-Length.")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise APIError(400, "Invalid Content-Length.") from None
            if not 0 < length <= MAX_BODY:
                raise APIError(413, "Request body is missing or too large.")
            try:
                data = json.loads(self.rfile.read(length))
            except (ValueError, UnicodeError):
                raise APIError(400, "Invalid JSON.") from None
            if not isinstance(data, dict):
                raise APIError(400, "Expected a JSON object.")
        # Browsers cannot issue this custom-header / JSON API cross-origin
        # without an allowed preflight. This server grants no CORS origins.
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            raise APIError(403, "Use the API from the plug-in page or pairing CLI.")
        psid = self.headers.get("X-VKS-Plugin-Session")
        return self.json(200, self.server.plugin.handle(path, psid, data))

    def dispatch(self, method):
        try:
            self.route(method)
        except APIError as exc:
            self.json(exc.status, {"error": str(exc)}, head=method == "HEAD")
        except (Problem, AuthError) as exc:
            self.json(409, {"error": str(exc)}, head=method == "HEAD")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except (TimeoutError, OSError):
            self.json(502, {"error": "An API or service dependency is unavailable. Check the enrolled endpoint and TLS trust."})
        except Exception as exc:
            # Never log headers, bodies, command lines or upstream credential responses.
            print(f"Plug-in operation failed ({type(exc).__name__})", file=sys.stderr, flush=True)
            self.json(500, {"error": "The plug-in could not finish this operation. Inspect the service and its run evidence."})

    def log_request(self, code="-", size="-"):
        # BaseHTTPRequestHandler includes the raw URL, which could contain credentials.
        pass

    def log_error(self, *args):
        # Malformed raw request lines are also untrusted and may contain a token.
        print("Rejected malformed plug-in HTTP request.", file=sys.stderr)

    def do_GET(self):
        self.dispatch("GET")

    def do_HEAD(self):
        self.dispatch("HEAD")

    def do_POST(self):
        self.dispatch("POST")


class Server(http.server.ThreadingHTTPServer):
    def finish_request(self, request, client_address):
        # TLS negotiation belongs in the worker thread and has its own deadline.
        request.settimeout(12)
        try:
            with self.tls.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client_address)
        except OSError:
            return

    def service_actions(self):
        self.plugin.reap()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, help="Enrolled vCenter, Supervisor and VKS routes, as JSON")
    parser.add_argument("--tls-cert", required=True)
    parser.add_argument("--tls-key", required=True)
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args(argv)
    settings = json.loads(Path(args.config).read_text())
    os.umask(0o077)
    state = Path(args.state_dir)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Only the optional blank fixture uses govc. Its placement and TLS trust come
    # from the administrator's enrollment even if the container has other defaults.
    os.environ["GOVC_URL"] = settings["vcenter"]
    if settings.get("vcenterCA"):
        os.environ["GOVC_TLS_CA_CERTS"] = settings["vcenterCA"]
    else:
        os.environ.pop("GOVC_TLS_CA_CERTS", None)
    plugin = Plugin(settings, state)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(args.tls_cert, args.tls_key)
    with Server((args.listen, args.port), Handler) as server:
        server.plugin = plugin
        server.tls = context
        server.serve_forever()


if __name__ == "__main__":
    main()
