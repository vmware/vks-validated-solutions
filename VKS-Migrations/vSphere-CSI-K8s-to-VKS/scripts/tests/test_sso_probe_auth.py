"""Verify that the SSO probe sends each credential only to its intended API."""

import argparse
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from sso_probe import auth


class OperatorAuthTest(unittest.TestCase):
    def setUp(self):
        env_patch = patch.dict(os.environ, {}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.parser = argparse.ArgumentParser()
        auth.add_auth_arguments(self.parser)

    def args(self, *args):
        return self.parser.parse_args(["--supervisor", "https://supervisor.example", *args])

    def test_scoped_login_uses_selected_namespace_and_guest_ca(self):
        os.environ["VKS_PROBE_SSO_PASSWORD"] = "test-password"
        session = auth.OperatorSession(self.args("--sso-user", "user@example"))
        with patch.object(session._wcp, "request") as post, patch.object(auth, "tls_context") as tls:
            post.return_value = (200, {"session_id": "guest-token", "guest_cluster_server": "guest.example",
                                       "guest_cluster_ca": "issued-certificate"})
            guest = session.guest_client("team", "orders", "https://guest.example:6443")
            post.assert_called_once_with("POST", "/wcp/login",
                                         {"guest_cluster_name": "orders", "guest_cluster_namespace": "team"})
            tls.assert_called_once_with(None, "issued-certificate")
            self.assertEqual(guest.address, ("guest.example", 6443))
            self.assertEqual(guest._authorization, "Bearer guest-token")

    def test_issued_guest_endpoint_must_agree_with_discovery(self):
        os.environ["VKS_PROBE_SSO_PASSWORD"] = "test-password"
        session = auth.OperatorSession(self.args("--sso-user", "user@example"))
        for server in ("other.example", "guest.example:8443", "http://guest.example", "https://x@guest.example"):
            with self.subTest(server=server), patch.object(session._wcp, "request") as post:
                post.return_value = (200, {"session_id": "guest-token", "guest_cluster_server": server})
                with self.assertRaises(auth.AuthError):
                    session.guest_client("team", "orders", "https://guest.example:6443")

    def test_preissued_tokens_bound_to_independent_origins(self):
        os.environ.update(VKS_PROBE_SUPERVISOR_TOKEN="supervisor-token", VKS_PROBE_GUEST_TOKEN="guest-token")
        session = auth.OperatorSession(self.args("--guest-api", "https://guest.example:6443"))
        self.assertEqual(session.supervisor_client().address, ("supervisor.example", 443))
        self.assertEqual(session.supervisor_client()._authorization, "Bearer supervisor-token")
        guest = session.guest_client("team", "orders", "https://guest.example:6443")
        self.assertEqual(guest._authorization, "Bearer guest-token")
        for endpoint in ("https://other.example:6443", "https://guest.example:443"):
            with self.subTest(endpoint=endpoint), self.assertRaises(auth.AuthError):
                session.guest_client("team", "orders", endpoint)

    def test_reject_ambiguous_credentials_and_unpinned_guest(self):
        with self.assertRaises(auth.AuthError):
            auth.OperatorSession(self.args())
        os.environ["VKS_PROBE_SUPERVISOR_TOKEN"] = "a"
        with self.assertRaises(auth.AuthError):
            auth.OperatorSession(self.args("--sso-user", "user@example"))
        os.environ["VKS_PROBE_GUEST_TOKEN"] = "b"
        with self.assertRaises(auth.AuthError):
            auth.OperatorSession(self.args())
        with self.assertRaises(auth.AuthError):
            auth.OperatorSession(self.args("--supervisor-api", "https://wrong.example:6443"))

    def test_redirect_is_never_followed(self):
        client = auth.ApiClient(("supervisor.example", 6443), auth.tls_context(), "Bearer test")
        with patch.object(auth.http.client, "HTTPSConnection") as factory:
            conn = factory.return_value
            conn.getresponse.return_value.status = 307
            with self.assertRaisesRegex(auth.AuthError, "redirect"):
                client.request("GET", "/api/v1/namespaces")
            factory.assert_called_once()
            conn.request.assert_called_once()
            conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
