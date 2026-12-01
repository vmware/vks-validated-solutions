"""Exercise the discovery and CnsRegisterVolume workflow with scripted Kubernetes APIs."""

import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import UUID

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from sso_probe import probe


USER = "sso:alice@example.test"
DISK = "c57d2bea-43a8-4578-841e-debc48c57864"
RUN = UUID("5ed8f091-0c1a-4563-80f8-824d6ba02ab9")
NAME = "sso-probe-" + RUN.hex
REG = f"/apis/{probe.REGISTER_API}/namespaces/team/cnsregistervolumes"
CLAIMS = "/api/v1/namespaces/team/persistentvolumeclaims"
RCR = f"{REG}/{NAME}"
PVC = f"{CLAIMS}/{NAME}"
PV = "/api/v1/persistentvolumes/imported-pv"
AUTHZ = "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews"
AUTHN = "/apis/authentication.k8s.io/v1/selfsubjectreviews"


def bound_pair(namespace, claim, volume, handle):
    meta = {"name": claim, "namespace": namespace, "uid": claim + "-uid"}
    pvc = {"metadata": meta, "status": {"phase": "Bound"}, "spec": {"volumeName": volume}}
    pv = {"metadata": {"uid": volume + "-uid"}, "status": {"phase": "Bound"},
          "spec": {"claimRef": dict(meta), "csi": {"driver": probe.DRIVER, "volumeHandle": handle}}}
    return pvc, pv


def identity_steps(user, cluster):
    return [("POST", AUTHN, 201, {"status": {"userInfo": {"username": user}}}),
            ("GET", "/api/v1/namespaces/kube-system", 200, {"metadata": {"uid": cluster}})]


def cluster_steps():
    gv = "cluster.x-k8s.io/v1beta2"
    clusters = [{"metadata": {"name": n}, "spec": {"controlPlaneEndpoint": {"host": n + ".test", "port": 6443}}}
                for n in ("other", "orders")]
    return [("GET", "/apis/cluster.x-k8s.io", 200, {"preferredVersion": {"groupVersion": gv}}),
            ("GET", f"/apis/{gv}/namespaces/team/clusters?limit=200", 200, {"metadata": {}, "items": clusters})]


class ProbeWorkflowTest(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.evidence = Path(private.name) / "evidence"
        self.args = SimpleNamespace(namespace="team", cluster="orders", target_namespace="apps",
                                    sso_user="EXAMPLE.TEST\\Alice", register=True, evidence_dir=self.evidence,
                                    vcenter="vc.test", datastore="/lab/datastore/shared", storage_policy="policy",
                                    supervisor="https://supervisor.test", timeout=1)
        self.session = Mock()

    def api(self, steps):
        """Unexpected paths or additional writes fail the test immediately."""
        client = Mock()
        def respond(method, path, body=None):
            self.assertTrue(steps, f"Unexpected {method} {path}")
            want_method, want_path, status, result = steps.pop(0)
            self.assertEqual((method, path), (want_method, want_path))
            return status, result
        client.request.side_effect = respond
        self.addCleanup(self.assertEqual, steps, [])
        return client

    def test_discovery_uses_selected_guest_and_resolves_its_storage(self):
        guest_claim, guest_pv = bound_pair("apps", "data", "guest-pv", "backing-claim")
        sup_claim, sup_pv = bound_pair("team", "backing-claim", "super-pv", DISK)
        sup = self.api(identity_steps(USER, "sup") + cluster_steps() + [
            ("GET", "/apis/" + probe.REGISTER_API, 200,
             {"resources": [{"name": "cnsregistervolumes", "namespaced": True, "verbs": ["create"]}]}),
            ("GET", CLAIMS + "?limit=200", 200, {"metadata": {}, "items": [sup_claim]}),
            ("GET", "/api/v1/persistentvolumes/super-pv", 200, sup_pv)])
        self.session.supervisor_client.return_value = sup
        self.session.guest_client.return_value = self.api(identity_steps(USER, "guest") + [
            ("GET", "/api/v1/namespaces/apps", 200, {}),
            ("GET", "/api/v1/namespaces/apps/persistentvolumeclaims?limit=200", 200,
             {"metadata": {}, "items": [guest_claim]}),
            ("GET", "/api/v1/persistentvolumes/guest-pv", 200, guest_pv)])
        _, report = probe.discover(self.session, self.args)
        self.session.guest_client.assert_called_once_with("team", "orders", "https://orders.test:6443")
        self.assertEqual(report["guestClaims"][0]["fcd"], DISK)
        self.assertEqual(report["guestClaims"][0]["supervisorPVC"], "backing-claim")

    def test_refuses_changed_operator_or_same_cluster(self):
        for user, cluster in (("sso:bob@example.test", "guest"), (USER, "sup")):
            with self.subTest(user=user, cluster=cluster):
                self.session.supervisor_client.return_value = self.api(identity_steps(USER, "sup") + cluster_steps())
                self.session.guest_client.return_value = self.api(identity_steps(user, cluster))
                with self.assertRaises(probe.Problem):
                    probe.discover(self.session, self.args)
        self.session.supervisor_client.return_value = self.api(identity_steps("sso:bob@example.test", "sup"))
        with self.assertRaises(probe.Problem):
            probe.discover(self.session, self.args)

    def preflight(self):
        return [("POST", AUTHZ, 201, {"status": {"allowed": True}}),
                ("GET", RCR, 404, {}), ("GET", PVC, 404, {}), ("POST", REG + "?dryRun=All", 201, {})]

    def test_server_dry_run_never_allocates_or_persists(self):
        self.args.register = False
        sup = self.api(self.preflight())
        with patch.object(probe, "create_disk") as allocate, patch.object(probe.uuid, "uuid4", return_value=RUN):
            result = probe.registration(sup, self.args, {})
        self.assertEqual(result, {"dryRun": "admitted", "persisted": False, "diskAllocated": False})
        allocate.assert_not_called()
        self.assertFalse(self.evidence.exists())

    def test_denial_precedes_disk_allocation(self):
        sup = self.api([("POST", AUTHZ, 201, {"status": {"allowed": False}})])
        with patch.object(probe, "create_disk") as allocate, self.assertRaises(probe.Problem):
            probe.registration(sup, self.args, {})
        allocate.assert_not_called()
        self.assertFalse(self.evidence.exists())

    def live_steps(self, failure=None):
        spec = {"pvcName": NAME, "accessMode": "ReadWriteOnce", "volumeID": DISK}
        cr = {"metadata": {"uid": "created"}, "spec": spec, "status": {"registered": True}}
        pvc, pv = bound_pair("team", NAME, "imported-pv", DISK)
        steps = self.preflight() + [("GET", PVC, 404, {}), ("POST", REG, 201, {"metadata": {"uid": "created"}}),
                                    ("GET", RCR, 200, cr)]
        if failure == "controller":
            cr["status"] = {"error": "quota webhook unavailable"}
            return steps
        if failure == "replaced-claim":
            pvc["metadata"]["uid"] = "replacement"
        if failure == "wrong-disk":
            pv["spec"]["csi"]["volumeHandle"] = str(RUN)
        return steps + [("GET", PVC, 200, pvc), ("GET", PV, 200, pv)]

    def register(self, sup):
        with (patch.object(probe.uuid, "uuid4", return_value=RUN),
              patch.object(probe, "create_disk", return_value=DISK),
              patch("sys.stderr", new_callable=io.StringIO)):
            return probe.registration(sup, self.args, {})

    def test_persistent_registration_checks_the_requested_fcd(self):
        sup = self.api(self.live_steps())
        result = self.register(sup)
        submitted = next(call.args[2] for call in sup.request.call_args_list if call.args[:2] == ("POST", REG))
        self.assertEqual(submitted["spec"], {"pvcName": NAME, "accessMode": "ReadWriteOnce", "volumeID": DISK})
        self.assertEqual(result["fcd"], DISK)
        self.assertEqual(result["pvcUID"], NAME + "-uid")
        self.assertEqual(json.loads((self.evidence / "verified.json").read_text()), result)

    def test_failed_registration_keeps_receipt_and_reports_no_verified_disk(self):
        for failure in ("replaced-claim", "wrong-disk", "controller"):
            with self.subTest(failure=failure):
                self.args.evidence_dir = self.evidence.with_name(failure)
                sup = self.api(self.live_steps(failure))
                with self.assertRaises(probe.Problem):
                    self.register(sup)
                self.assertTrue((self.args.evidence_dir / "created.json").is_file())
                self.assertFalse((self.args.evidence_dir / "verified.json").exists())


if __name__ == "__main__":
    unittest.main()
