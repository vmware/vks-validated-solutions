"""Verify exactly what the local pairing helper sends to the enrolled service."""

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from client_plugin import pair
from sso_probe.auth import AuthError


class PairTests(unittest.TestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.auth = patches.enter_context(patch.object(pair, "OperatorSession"))
        self.session = self.auth.return_value
        self.supervisor = self.session.supervisor_client.return_value
        self.guest = self.session.guest_client.return_value
        self.supervisor.bearer_token.return_value = "supervisor-api-session"
        self.guest.bearer_token.return_value = "guest-api-session"
        self.identity = patches.enter_context(patch.object(pair, "identity"))
        self.identity.side_effect = [{"user": "sso:alice@example.test"}, {"user": "sso:alice@example.test"}]
        self.choose = patches.enter_context(patch.object(pair, "choose_cluster",
            return_value=(["orders"], "orders", "https://guest.example.test:6443")))
        self.trust = patches.enter_context(patch.object(pair, "tls_context"))
        self.https = patches.enter_context(patch.object(pair.http.client, "HTTPSConnection"))
        self.conn = self.https.return_value
        self.reply = self.conn.getresponse.return_value
        self.reply.status = 200
        self.reply.read.return_value = b'{"paired": true}'
        self.args = SimpleNamespace(plugin="https://plugin.example.test:8443", plugin_ca="plugin-ca.pem",
            namespace="team", cluster="orders", sso_user="EXAMPLE.TEST\\Alice")
        self.output = patches.enter_context(redirect_stdout(StringIO()))

    def test_sends_only_two_api_scoped_sessions_over_enrolled_tls_origin(self):
        pair.pair(self.args, " code ")
        self.trust.assert_called_once_with("plugin-ca.pem")
        self.https.assert_called_once_with("plugin.example.test", 8443, context=self.trust.return_value, timeout=40)
        self.choose.assert_called_once_with(self.supervisor, "team", "orders")
        self.session.guest_client.assert_called_once_with("team", "orders", "https://guest.example.test:6443")
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/pair/complete"))
        self.assertEqual(headers, {"Accept": "application/json", "Content-Type": "application/json"})
        self.assertEqual(json.loads(body), {"code": "code", "supervisorToken": "supervisor-api-session",
                                           "guestToken": "guest-api-session"})
        self.conn.close.assert_called_once_with()
        for secret in ("code", "supervisor-api-session", "guest-api-session"):
            self.assertNotIn(secret, self.output.getvalue())

    def test_different_supervisor_operator_stops_before_guest_login_or_upload(self):
        self.identity.side_effect = [{"user": "sso:bob@example.test"}]
        with self.assertRaisesRegex(ValueError, "Supervisor authenticated a different operator"):
            pair.pair(self.args, "code")
        self.choose.assert_not_called()
        self.session.guest_client.assert_not_called()
        self.https.assert_not_called()

    def test_different_guest_operator_stops_before_upload(self):
        self.identity.side_effect = [{"user": "sso:alice@example.test"}, {"user": "sso:bob@example.test"}]
        with self.assertRaisesRegex(ValueError, "guest authenticated a different operator"):
            pair.pair(self.args, "code")
        self.https.assert_not_called()
        self.supervisor.bearer_token.assert_not_called()
        self.guest.bearer_token.assert_not_called()

    def test_http_origin_rejected_before_login(self):
        self.args.plugin = "http://plugin.example.test"
        with self.assertRaisesRegex(AuthError, "HTTPS"):
            pair.pair(self.args, "code")
        self.auth.assert_not_called()
        self.https.assert_not_called()

    def test_service_must_confirm_pairing(self):
        self.reply.read.return_value = b'{"paired": false}'
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            pair.pair(self.args, "code")
        self.conn.close.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
