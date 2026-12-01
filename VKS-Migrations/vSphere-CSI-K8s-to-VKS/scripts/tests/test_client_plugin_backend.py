"""Verify session binding, reusable discovery and one-shot approval without a lab."""

import os
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from client_plugin.backend import Plugin
from client_plugin.server import Handler
from client_plugin.vcenter import APIError, VCenter
from console.kube import Problem


USER = "EXAMPLE.TEST\\Alice"
SDK = "sdk-session-one"
CONFIG = {
    "vcenter": "https://vc.example.test", "vcenterGuid": "guid", "ssoDomain": "example.test",
    "supervisor": "https://supervisor.example.test",
    "routes": [{"id": "orders", "hostingNamespace": "team", "cluster": "orders-vks",
                "guestAPI": "https://guest.example.test:6443", "storagePolicy": "policy", "datastore": "/dc/datastore/lab"}],
}


class Endpoint:
    """The client identity comes from a distinct response at each enrolled origin."""

    def __init__(self, address, user, groups):
        self.address = address
        self.user = user
        self.groups = groups

    def request(self, method, path, body=None):
        if path.endswith("/selfsubjectreviews"):
            return 201, {"status": {"userInfo": {"username": self.user, "groups": self.groups}}}
        if path.endswith("/namespaces/kube-system"):
            return 200, {"metadata": {"uid": self.address[0]}}
        raise AssertionError(path)


class PluginTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.plugin = Plugin(CONFIG, tmp.name)
        self.verify = Mock(return_value=USER)
        self.plugin.vcenter.identity = self.verify
        self.supervisor = Endpoint(("supervisor.example.test", 443), "sso:alice@example.test",
                                   ["sso:Administrators@example.test"])
        self.guest = Endpoint(("guest.example.test", 6443), "sso:alice@example.test", [])
        def connect(address, _ctx, token):
            self.assertEqual(token, "Bearer " + ("sup-token" if address == self.supervisor.address else "guest-token"))
            return self.supervisor if address == self.supervisor.address else self.guest
        interfaces = patch("client_plugin.backend.ApiClient", side_effect=connect)
        interfaces.start()
        self.addCleanup(interfaces.stop)
        choose = patch("client_plugin.backend.probe.choose_cluster",
                       return_value=(["orders-vks"], "orders-vks", "https://guest.example.test:6443"))
        self.choose = choose.start()
        self.addCleanup(choose.stop)
        self.route = {"route": "orders"}

    def code(self, psid=SDK):
        return self.plugin.handle("/api/pair/start", psid, self.route)["code"]

    def pair(self, code):
        return self.plugin.handle("/api/pair/complete", None, {
            "code": code, "supervisorToken": "sup-token", "guestToken": "guest-token"})

    def test_vcenter_clones_one_time_ticket_and_releases_only_clone(self):
        guid = "f81D4fAe-7Dec-11d0-a765-00A0c91E6bf6"
        vc = VCenter({**CONFIG, "vcenterGuid": guid})
        vc.call = Mock(side_effect=[
            ({"session_clone_ticket": "single-use-ticket"}, None),
            ({"sessionManager": {"value": "manager"}, "about": {"instanceUuid": guid.upper()}}, None),
            ({"userName": USER, "key": "public-session-key"}, "private-clone-cookie"), ({}, None)])
        self.assertEqual(vc.identity(SDK), USER)
        calls = vc.call.call_args_list
        self.assertEqual(calls[0].args[2:], ({"vmware-api-session-id": SDK}, {"vc_guid": guid}))
        self.assertEqual(calls[2].kwargs["body"], {"cloneTicket": "single-use-ticket"})
        self.assertEqual(calls[3].args[2], {"vmware-api-session-id": "private-clone-cookie"})

    def test_invalid_or_different_vcenter_never_clones(self):
        vc = VCenter(CONFIG)
        vc.call = Mock(return_value=({"about": {"instanceUuid": "different"}}, None))
        with self.assertRaisesRegex(APIError, "enrolled instance"):
            vc.clone_identity("ticket")
        self.assertEqual(vc.call.call_count, 1)

    def test_single_use_pair_bound_to_exact_browser(self):
        code = self.code()
        self.assertTrue(self.pair(code)["paired"])
        with self.assertRaisesRegex(APIError, "invalid or expired"):
            self.pair(code)
        self.assertEqual(self.plugin.handle("/api/session", SDK, {})["pairedRoute"], "orders")
        self.assertIsNone(self.plugin.handle("/api/session", "another-session", {})["pairedRoute"])
        self.assertEqual(self.verify.call_count, 3)
        self.plugin.handle("/api/disconnect", SDK, {})
        self.assertIsNone(self.plugin.handle("/api/session", SDK, {})["pairedRoute"])

    def test_pairing_command_uses_only_enrolled_workstation_settings(self):
        configured = {"pluginURL": "https://[2001:db8::1]:8443/", "pluginCA": "~/lab's CAs/plugin.pem",
                      "supervisorCA": "/workstation/trust/supervisor.pem"}
        settings = {**CONFIG, "supervisorCA": "/config/supervisor.pem", "pairing": configured}
        self.plugin = Plugin(settings, self.plugin.state)
        self.plugin.vcenter.identity = self.verify
        body = json.dumps({**self.route, "pairing": {"pluginURL": "https://from-request.test"}}).encode()
        headers = {"Content-Type": "application/json", "X-Forwarded-Host": "proxy.test"}
        self.assertEqual(self.http("POST", "/api/pair/start", body, headers)[0], 401)
        status, _, reply = self.http("POST", "/api/pair/start", body, {**headers, "X-VKS-Plugin-Session": SDK})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(reply)["pairing"], {**configured, "pluginURL": "https://[2001:db8::1]:8443"})
        self.assertNotIn(b"/config/supervisor.pem", reply)
        self.assertNotIn("pairing", self.plugin.handle("/api/session", SDK, {}))

    def test_legacy_and_system_trusted_pairing(self):
        self.assertNotIn("pairing", self.plugin.handle("/api/pair/start", SDK, self.route))
        pairing = {"pluginURL": "https://plugin.example.test"}
        plugin = Plugin({**CONFIG, "pairing": pairing}, self.plugin.state)
        plugin.vcenter.identity = self.verify
        self.assertEqual(plugin.handle("/api/pair/start", SDK, self.route)["pairing"], pairing)

    def test_invalid_pairing_enrollment_fails_at_startup(self):
        for config in (None, {}, {"pluginURL": "http://plugin.example.test"},
                       {"pluginURL": "https://plugin.example.test:65536"},
                       {"pluginURL": "https://user@plugin.example.test"},
                       {"pluginURL": "https://plugin.example.test/path"},
                       {"pluginURL": "https://$PLUGIN_URL"},
                       {"pluginURL": "https://plugin.example.test\n"},
                       {"pluginURL": "https://plugin.example.test", "pluginCA": 123},
                       {"pluginURL": "https://plugin.example.test", "supervisorCA": "a\nb"},
                       {"pluginURL": "https://plugin.example.test", "token": "private"}):
            with self.subTest(config=config), self.assertRaisesRegex(ValueError, "pairing"):
                Plugin({**CONFIG, "pairing": config}, self.plugin.state)

    def test_pair_requires_same_user_in_both_clusters_and_real_group(self):
        for field, value, target in (("groups", ["sso:Administrators@wrong.test"], self.supervisor),
                                     ("user", "sso:bob@example.test", self.guest),
                                     ("user", "system:serviceaccount:example:alice", self.supervisor)):
            with self.subTest(value=value), patch.object(target, field, value):
                with self.assertRaises(APIError):
                    self.pair(self.code())
                self.assertIsNone(self.plugin.handle("/api/session", SDK, {})["pairedRoute"])

    def test_expired_code_and_changed_guest_endpoint_are_rejected(self):
        code = self.code()
        self.plugin.browser(SDK).exchange_deadline = 0
        with self.assertRaisesRegex(APIError, "expired"):
            self.pair(code)
        self.choose.return_value = (["orders-vks"], "orders-vks", "https://unrelated.test:6443")
        with self.assertRaisesRegex(APIError, "endpoint differs"):
            self.pair(self.code())

    def test_recheck_group_and_reject_cross_route_for_paired_user(self):
        self.pair(self.code())
        with self.assertRaisesRegex(APIError, "selected route"):
            self.plugin.handle("/api/discover", SDK, {"route": "different", "namespace": "apps"})
        self.supervisor.groups.clear()
        with self.assertRaisesRegex(APIError, "Administrators"):
            self.plugin.handle("/api/discover", SDK, {**self.route, "namespace": "apps"})

    def test_discovery_issues_single_use_registration_approval_even_on_failure(self):
        self.pair(self.code())
        with patch("client_plugin.backend.probe.discover", return_value=(self.supervisor, {"ok": True})):
            read = self.plugin.handle("/api/discover", SDK, {**self.route, "namespace": "apps"})
        approve = {"review": read["review"], "mode": "register"}
        with patch.dict(os.environ, {"GOVC_USERNAME": "fixture", "GOVC_PASSWORD": "fake"}), \
                patch("client_plugin.backend.probe.registration", side_effect=Problem("controller failed")) as register:
            with self.assertRaises(Problem):
                self.plugin.handle("/api/register", SDK, approve)
            with self.assertRaisesRegex(APIError, "Discover the destination again"):
                self.plugin.handle("/api/register", SDK, approve)
            self.assertEqual(register.call_count, 1)

    def http(self, method, path, body=b"", headers=None):
        request = [f"{method} {path} HTTP/1.1", "Host: service.test", "Connection: close",
                   f"Content-Length: {len(body)}"]
        request.extend(f"{k}: {v}" for k, v in (headers or {}).items())
        stream = io.BytesIO(("\r\n".join(request) + "\r\n\r\n").encode() + body)
        response = io.BytesIO()
        connection = Mock()
        connection.makefile.return_value = stream
        connection.sendall.side_effect = response.write
        Handler(connection, ("127.0.0.1", 1), type("TestServer", (), {"plugin": self.plugin})())
        head, data = response.getvalue().split(b"\r\n\r\n", 1)
        return int(head.split()[1]), head, data

    def test_http_boundary_and_health(self):
        code, head, body = self.http("GET", "/healthz")
        self.assertEqual((code, json.loads(body)), (200, {"ready": True}))
        self.assertIn(b"no-store", head)
        self.assertEqual(self.http("GET", "/api/session")[0], 401)
        self.assertEqual(self.http("POST", "/api/pair/complete", b"code=fake")[0], 415)
        auth = {"Content-Type": "application/json", "X-VKS-Plugin-Session": SDK}
        self.assertEqual(self.http("POST", "/api/pair/start", b"{}", {**auth, "Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.http("GET", "/api/session?token=redacted", headers=auth)[0], 400)
        status, _, info = self.http("GET", "/api/session", headers=auth)
        self.assertEqual((status, json.loads(info)["user"]), (200, USER))


if __name__ == "__main__":
    unittest.main()
