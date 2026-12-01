"""Offline checks for the administrator's create-only ExtensionManager registration."""

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from client_plugin import register


class RegistrationTests(unittest.TestCase):
    url = "https://plugin.example.test/plugin.json"
    contact = "platform@example.test"

    def test_manifest_uses_versions_accepted_by_vsphere_9(self):
        manifest = json.loads(register.MANIFEST.read_text())
        supported = {"1.0.0", "1.0.1", "1.1.0", "1.2.0"}
        self.assertIn(manifest["manifestVersion"], supported)
        self.assertIn(manifest["requirements"]["plugin.api.version"], supported)

    def vcenter(self, returned_uuid="instance-1", existing=None):
        vc = Mock(vim="/sdk/vim25/8.0.3.0", guid="InStAnCe-1")
        content = {
            "about": {"instanceUuid": returned_uuid},
            "sessionManager": {"value": "SessionManager"},
            "extensionManager": {"value": "ExtensionManager"},
        }
        replies = {"content": (content, None), "Login": ({}, "own-session"),
                   "FindExtension": (existing, None), "RegisterExtension": ({}, None), "Logout": ({}, None)}
        vc.call.side_effect = lambda method, path, *args, **kwargs: replies[path.rsplit("/", 1)[1]]
        return vc

    def test_create_and_logout(self):
        vc = self.vcenter()
        record = register.extension(self.url, "verified PEM certificate", self.contact)
        register.register(vc, "installer", "test-password", record)
        calls = vc.call.call_args_list
        self.assertEqual([call.args[1].rsplit("/", 1)[1] for call in calls],
                         ["content", "Login", "FindExtension", "RegisterExtension", "Logout"])
        self.assertEqual(calls[3].args[2], {"vmware-api-session-id": "own-session"})
        self.assertEqual(calls[3].args[3], {"extension": record})
        self.assertEqual(record["client"][0]["type"], "vsphere-client-remote")
        self.assertEqual(record["server"][0]["url"], self.url)
        self.assertEqual(record["server"][0]["serverCertificate"], "verified PEM certificate")
        self.assertEqual(record["server"][0]["type"], "MANIFEST_SERVER")
        self.assertEqual(record["server"][0]["_typeName"], "ExtensionServerInfo")
        self.assertEqual(record["client"][0]["_typeName"], "ExtensionClientInfo")

    def test_already_registered_never_overwrites(self):
        vc = self.vcenter(existing={"key": register.KEY, "version": "0.0.1"})
        with self.assertRaisesRegex(ValueError, "already registered"):
            register.register(vc, "installer", "test-password", {})
        self.assertEqual([call.args[1].rsplit("/", 1)[1] for call in vc.call.call_args_list],
                         ["content", "Login", "FindExtension", "Logout"])

    def test_wrong_instance_rejected_before_login(self):
        vc = self.vcenter(returned_uuid="another-instance")
        with self.assertRaisesRegex(ValueError, "GUID"):
            register.register(vc, "installer", "test-password", {})
        self.assertEqual(vc.call.call_count, 1)

    @patch.object(register.http.client, "HTTPSConnection")
    def test_manifest_and_pem_are_from_same_verified_connection(self, connect):
        connection = connect.return_value
        response = connection.getresponse.return_value
        response.status = 200
        response.read.return_value = register.MANIFEST.read_bytes()
        connection.sock.getpeercert.return_value = b"example DER data"
        pem = register.manifest_certificate(self.url, None)
        self.assertIn("-----BEGIN CERTIFICATE-----", pem)
        self.assertTrue(connect.call_args.kwargs["context"].check_hostname)
        self.assertTrue(connection.sock.getpeercert.call_args.kwargs["binary_form"])
        connection.request.assert_called_once_with("GET", "/plugin.json", headers={"Accept": "application/json"})
        connection.close.assert_called_once()
        response.read.return_value = json.dumps({"another": "manifest"}).encode()
        with self.assertRaisesRegex(ValueError, "differs"):
            register.manifest_certificate(self.url, None)
        self.assertEqual(connection.close.call_count, 2)


if __name__ == "__main__":
    unittest.main()
