"""Drive the paired plug-in endpoints through the console's stateful Bash fixture."""

from copy import copy
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import test_client_plugin_backend as auth_fixture
import test_migration_console as console_fixture
from client_plugin.migrations import MigrationService
from client_plugin.vcenter import APIError
from console.kube import Problem


class JournalRemountTests(unittest.TestCase):
    def setUp(self):
        private_dir = tempfile.TemporaryDirectory()
        self.addCleanup(private_dir.cleanup)
        self.root = Path(private_dir.name)
        self.state = self.root / "state"
        self.config = {"sources": {"test": {}}}

    def test_reopen_after_fsgroup_remount(self):
        service = MigrationService(self.config, self.state)
        service.worker.file_lock.close()
        journal = self.state / "migrations"
        marker = journal / "retained-marker"
        marker.write_text("original journal")
        journal.chmod(0o2770)
        parent_mode = self.state.stat().st_mode
        restarted = MigrationService(self.config, self.state)
        self.addCleanup(restarted.worker.file_lock.close)
        self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o700)
        self.assertEqual(marker.read_text(), "original journal")
        self.assertEqual(self.state.stat().st_mode, parent_mode)

    def test_refuses_foreign_owner(self):
        self.state.mkdir()
        journal = self.state / "migrations"
        journal.mkdir()
        journal.chmod(0o770)
        with patch("client_plugin.migrations.os.geteuid", return_value=os.geteuid() + 1):
            with self.assertRaises(PermissionError):
                MigrationService(self.config, self.state)
        self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o770)
        self.assertFalse((journal / ".worker.lock").exists())

    def test_refuses_journal_symlink(self):
        self.state.mkdir()
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        unrelated.chmod(0o750)
        (self.state / "migrations").symlink_to(unrelated, target_is_directory=True)
        with self.assertRaises(OSError):
            MigrationService(self.config, self.state)
        self.assertEqual(stat.S_IMODE(unrelated.stat().st_mode), 0o750)
        self.assertFalse((unrelated / ".worker.lock").exists())


# The shared kubectl fixture identifies each API by kubeconfig filename. Read
# the session-bearing file just as kubectl would, then send the call to that API.
SESSION_KUBECTL = r'''
import json, os, pathlib, sys
root = pathlib.Path(os.environ["MOCK_DIR"])
args = sys.argv[1:]
for i, arg in enumerate(args):
    if arg == "--kubeconfig" or arg.startswith("--kubeconfig="):
        separate = arg == "--kubeconfig"
        path = pathlib.Path(args[i + 1] if separate else arg.split("=", 1)[1])
        target = {"vks.json": ("vks", "guest-token", "dst"),
                  "supervisor.json": ("supervisor", "sup-token", "sup")}.get(path.name)
        if target:
            context, token, role = target
            config = json.loads(path.read_text())
            assert config["users"] == [{"name": "operator", "user": {"token": token}}]
            assert config["current-context"] == context
            if "--context" in args:
                assert args[args.index("--context") + 1] == context
            else:
                assert "--context=" + context in args
            with (root / "paired-api-calls").open("a") as calls:
                calls.write(role + "\n")
            if separate:
                args[i + 1] = str(root / role)
            else:
                args[i] = "--kubeconfig=" + str(root / role)
        break
exe = str(root / "fixture-kubectl")
os.execv(exe, [exe, *args])
'''


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.lab = console_fixture.ConsoleTest()
        self.addCleanup(self.lab.doCleanups)
        self.lab.setUp()
        self.auth = auth_fixture.PluginTests()
        self.addCleanup(self.auth.doCleanups)
        self.auth.setUp()
        self.auth.plugin.routes["orders"].update(storageClass="policy", backupLocation="bucket")
        self.auth.pair(self.auth.code())

        src = self.lab.cfg.source
        self.service = MigrationService({"sources": {"source": {"kubeconfig": src.kubeconfig,
                                         "context": src.context, "namespace": src.namespace}},
                                        "controllerBinary": sys.executable}, self.lab.root)
        self.addCleanup(self.service.worker.file_lock.close)
        self.auth.plugin.migrations = self.service
        self.scratch = []
        self.reviews = []
        self.deny_resource = None
        resolve = self.service.connections

        def fixture_connections(route, directory, sup_token, guest_token):
            connections = resolve(route, directory, sup_token, guest_token)
            self.scratch.append(Path(directory))
            original = connections.destinations[route["id"]]
            vks, sup = copy(self.lab.cfg.destination), copy(self.lab.cfg.supervisor)
            for cluster, settings in [(vks, original.vks), (sup, original.supervisor)]:
                cluster.kubeconfig, cluster.context = settings.kubeconfig, settings.context
                self.assertEqual(Path(cluster.kubeconfig).stat().st_mode & 0o777, 0o600)
            connections.sources["source"] = src
            connections.destinations[route["id"]] = console_fixture.Destination(vks, sup, original.policy)
            return connections

        self.service.connections = fixture_connections
        original_create = console_fixture.FixtureCluster.create

        def create(cluster, obj, dry=False):
            if obj["kind"] == "SelfSubjectAccessReview":
                attrs = obj["spec"]["resourceAttributes"]
                self.reviews.append((cluster.role, attrs["verb"], attrs["group"], attrs["resource"], attrs.get("namespace")))
                return {"status": {"allowed": self.deny_resource != attrs["resource"]}}
            return original_create(cluster, obj, dry)

        replacement = patch.object(console_fixture.FixtureCluster, "create", create)
        replacement.start()
        self.addCleanup(replacement.stop)
        kubectl = self.lab.root / "kubectl"
        kubectl.rename(self.lab.root / "fixture-kubectl")
        kubectl.write_text("#!" + sys.executable + "\n" + SESSION_KUBECTL)
        kubectl.chmod(0o755)
        self.selection = {"route": "orders", "source": "source", "sourceNamespace": "default", "namespace": "default"}

    def action(self, name, **data):
        return self.auth.plugin.handle("/api/migrations/" + name, auth_fixture.SDK, {**self.selection, **data})

    def approval(self):
        workload = self.action("scan")["workloads"][0]
        self.assertTrue(all(not path.exists() for path in self.scratch))
        return {"review": workload["review"], "workload": workload["name"], "protected": True,
                "snapshotClass": "rollback", "verification": "none"}

    def settled(self, run_id):
        worker = self.service.worker
        deadline = time.monotonic() + 60
        while worker.active and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertIsNone(worker.active)
        self.assertTrue(all(not path.exists() for path in self.scratch))
        return json.loads(worker.path(run_id).read_text())

    def test_scoped_sessions_drive_cutover_and_record_real_actor(self):
        approval = self.approval()
        # A browser-supplied actor must not reach either durable authorization record.
        run = self.action("start", **approval, user="forged", approvedBy="forged")["id"]
        ready = self.settled(run)
        self.assertEqual(ready["state"], "ready", ready)
        self.assertEqual(ready["approvedBy"], auth_fixture.USER)
        self.assertEqual(self.reviews, [
            ("dst", "create", "", "persistentvolumes", None), ("dst", "create", "", "persistentvolumeclaims", "default"),
            ("dst", "create", "velero.io", "restores", "velero"), ("dst", "patch", "apps", "deployments", "default")])
        self.assertEqual(set((self.lab.root / "paired-api-calls").read_text().splitlines()), {"sup", "dst"})
        self.assertEqual(self.lab.cfg.source.get("pv", "source-pv")["status"]["phase"], "Released")
        self.assertEqual(self.lab.cfg.destination.get("deployment", "orders")["spec"]["replicas"], 0)
        self.action("activate", id=run, confirmed=True, signedOffBy="forged")
        completed = self.settled(run)
        self.assertEqual(completed["state"], "complete", completed)
        self.assertEqual(completed["signedOffBy"], auth_fixture.USER)
        self.assertEqual(self.lab.cfg.destination.get("deployment", "orders")["spec"]["replicas"], 2)
        self.assertEqual([r["id"] for r in self.action("runs")["runs"]], [run])
        for path in self.service.worker.directory.rglob("*"):
            if path.is_file():
                contents = path.read_bytes()
                for secret in (b"sup-token", b"guest-token", auth_fixture.SDK.encode()):
                    self.assertNotIn(secret, contents, path)

    def test_revoked_group_and_missing_write_access_stop_before_downtime(self):
        approval = self.approval()
        groups = self.auth.supervisor.groups
        group = groups.pop()
        with self.assertRaisesRegex(APIError, "Administrators"):
            self.action("start", **approval, groups=[group])
        self.assertEqual(self.reviews, [])
        groups.append(group)
        self.deny_resource = "restores"
        with self.assertRaisesRegex(Problem, "cannot create restores"):
            self.action("start", **approval)
        self.assertTrue(all(not path.exists() for path in self.scratch))
        self.assertEqual(self.action("runs")["runs"], [])
        self.assertEqual(self.lab.cfg.source.get("deployment", "orders")["spec"]["replicas"], 2)
        self.assertEqual(self.lab.cfg.source.get("pv", "source-pv")["status"]["phase"], "Bound")


if __name__ == "__main__":
    unittest.main()
