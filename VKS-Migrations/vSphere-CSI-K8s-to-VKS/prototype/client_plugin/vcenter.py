"""Verify a vSphere Client plug-in session against its enrolled vCenter."""

import http.client
import json
from urllib.parse import quote

from sso_probe.auth import origin, tls_context


class APIError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class VCenter:
    # This wire version is available on vCenter 8 U3 and 9.x.
    vim = "/sdk/vim25/8.0.3.0"

    def __init__(self, settings):
        self.address = origin(settings["vcenter"])
        # The Client clone-ticket API expects the GUID's original letter case.
        self.guid = settings["vcenterGuid"]
        self.tls = tls_context(settings.get("vcenterCA"))

    def call(self, method, path, headers=None, body=None):
        # A browser can provide a PSID but cannot choose where it will be sent.
        conn = http.client.HTTPSConnection(*self.address, context=self.tls, timeout=12)
        try:
            conn.request(method, path, body=json.dumps(body) if body is not None else None,
                         headers={"Accept": "application/json", "Content-Type": "application/json", **(headers or {})})
            reply = conn.getresponse()
            raw = reply.read(1024 * 1024 + 1)
            if reply.status in (401, 403):
                raise APIError(reply.status, "vCenter rejected the plug-in session.")
            if not 200 <= reply.status < 300 or len(raw) > 1024 * 1024:
                raise APIError(502, f"vCenter session verification returned HTTP {reply.status}.")
            return (json.loads(raw) if raw else {}, reply.getheader("vmware-api-session-id"))
        except (ValueError, OSError, http.client.HTTPException):
            raise APIError(502, "Cannot verify the plug-in session against the configured vCenter.") from None
        finally:
            conn.close()

    def clone_identity(self, ticket):
        service, _ = self.call("GET", self.vim + "/ServiceInstance/ServiceInstance/content")
        if service.get("about", {}).get("instanceUuid", "").casefold() != self.guid.casefold():
            raise APIError(403, "The vCenter instance differs from the enrolled instance.")
        manager = service["sessionManager"]["value"]
        path = self.vim + "/SessionManager/" + quote(manager, safe="")
        session, cookie = self.call("POST", path + "/CloneSession", body={"cloneTicket": ticket})
        if not cookie:
            raise APIError(502, "vCenter did not return the cloned session credential.")
        try:
            user = session.get("userName")
            if not user or session.get("extensionSession"):
                raise APIError(403, "An individual vSphere Client login is required.")
            return user
        finally:
            # Only the clone belongs to this backend. The user's UI login remains active.
            self.call("POST", path + "/Logout", {"vmware-api-session-id": cookie}, {})

    def identity(self, psid):
        ticket, _ = self.call("POST", "/api/ui/vcenter/session/clone-ticket",
                              {"vmware-api-session-id": psid}, {"vc_guid": self.guid})
        if not isinstance(ticket.get("session_clone_ticket"), str):
            raise APIError(502, "vCenter did not return a plug-in session clone ticket.")
        return self.clone_identity(ticket["session_clone_ticket"])
