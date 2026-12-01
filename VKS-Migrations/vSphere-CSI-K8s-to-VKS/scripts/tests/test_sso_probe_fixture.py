import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "prototype"))
from sso_probe import fixture


class FixtureTests(unittest.TestCase):
    datastore = "/dc/datastore/lab-vsan"
    policy = "00000000-0000-4000-8000-000000000001"
    disk_id = "00000000-0000-4000-8000-000000000002"
    name = "sso-probe-" + "f" * 32

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.receipts = Path(work.name)
        self.environment = {"GOVC_URL": "https://vc.lab/sdk", "GOVC_USERNAME": "test",
                            "GOVC_PASSWORD": "vcenter-login", "GOVC_INSECURE": "1",
                            "KUBECONFIG": "old-credential", "VKS_PROBE_SSO_PASSWORD": "sso-login",
                            "VKS_PROBE_SUPERVISOR_TOKEN": "supervisor-token", "VKS_PROBE_GUEST_TOKEN": "guest-token",
                            "GOVC_DATASTORE_CLUSTER": "wrong-datastore-selection"}
        self.commands = []
        self.disk_name = self.name
        self.unknown_create_result = False

    def govc(self, argv, **kwargs):
        _, command, *args = argv
        self.commands.append(command)
        self.assertNotIn("sso-login", kwargs["env"].values())
        self.assertNotIn("guest-token", kwargs["env"].values())
        self.assertNotIn("supervisor-token", kwargs["env"].values())
        self.assertNotIn("KUBECONFIG", kwargs["env"])
        self.assertNotIn("GOVC_DATASTORE_CLUSTER", kwargs["env"])
        self.assertEqual(kwargs["env"]["GOVC_INSECURE"], "false")
        self.assertEqual(kwargs["env"]["GOVC_PERSIST_SESSION"], "false")
        if command == "namespace.info":
            result = {"cluster": "domain-c1", "storage_specs": [{"policy": self.policy}]}
        elif command == "session.login":
            result = {"api_server_cluster_endpoint": "supervisor.lab"}
        elif command == "ls":
            result = "Datastore:datastore-1"
        elif command == "storage.policy.info":
            result = {"policies": [{"compatibleDatastores": ["lab-vsan"]}]}
        elif command == "disk.create":
            self.assertEqual(args, ["-ds", self.datastore, "-profile", self.policy, "-size", "1GiB", self.name])
            if self.unknown_create_result:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            result = self.disk_id
        elif command == "disk.ls" and "-q" in args:
            self.assertNotIn("-ds", args)
            result = {"objects": None}
        elif command == "disk.ls":
            self.assertEqual(args[-1], self.disk_id)
            result = {"objects": [{"config": {"id": {"id": self.disk_id}, "name": self.disk_name,
                       "capacityInMB": 1024, "backing": {"datastore": {"type": "Datastore", "value": "datastore-1"}}}}]}
        else:
            self.fail(f"Unexpected govc command {command}")
        return subprocess.CompletedProcess(argv, 0, result if isinstance(result, str) else json.dumps(result), "")

    def create(self, supervisor="https://supervisor.lab"):
        with patch.dict(os.environ, self.environment, clear=True), patch.object(subprocess, "run", self.govc):
            return fixture.create_disk("vc.lab", self.datastore, self.policy, self.name,
                                       self.receipts, supervisor, "test-ns")

    def test_records_the_issued_disk_and_checks_it_by_id(self):
        self.assertEqual(self.create(), self.disk_id)
        created = json.loads((self.receipts / "disk-created.json").read_text())
        self.assertEqual(created["fcdUUID"], self.disk_id)
        self.assertEqual(created["datastoreRef"], "Datastore:datastore-1")

    def test_does_not_repeat_an_allocation_with_a_lost_response(self):
        self.unknown_create_result = True
        with self.assertRaisesRegex(RuntimeError, "disk-intent.json"):
            self.create()
        self.assertTrue((self.receipts / "disk-intent.json").exists())
        self.assertFalse((self.receipts / "disk-created.json").exists())
        with self.assertRaises(FileExistsError):
            self.create()
        self.assertEqual(self.commands.count("disk.create"), 1)

    def test_wrong_supervisor_stops_before_allocation(self):
        for endpoint in ("https://other.lab", "https://supervisor.lab:9443"):
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(ValueError, "Supervisor"):
                self.create(endpoint)
        self.assertNotIn("disk.create", self.commands)

    def test_mismatched_disk_is_recorded_and_never_accepted(self):
        self.disk_name = "pre-existing-workload"
        with self.assertRaisesRegex(RuntimeError, "identity"):
            self.create()
        self.assertEqual(json.loads((self.receipts / "disk-created.json").read_text())["fcdUUID"], self.disk_id)
        self.assertNotIn("disk.rm", self.commands)


if __name__ == "__main__":
    unittest.main()
