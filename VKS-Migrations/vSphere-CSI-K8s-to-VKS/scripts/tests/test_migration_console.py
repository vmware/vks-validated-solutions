"""Exercise the normal worker entry point and the real Bash cutover with simulated APIs."""

from copy import copy, deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from test_zero_copy_script import FCD, MOCK, initial_state

METHOD = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(METHOD / "prototype"))
from console import discovery, operations, sample, workflow
from console.connections import Connections, Destination, destination_choice, source_choice
from console.kube import BACKUP_LABEL, Cluster, DRIVER, Problem, RUN_UID
from console.server import Worker

HASH = "7" * 64


class FixtureCluster:
    """The Bash API double owns disk state; these objects model the other controllers."""

    owned = Cluster.owned
    delete_reader = Cluster.delete_reader
    scale = Cluster.scale

    def __init__(self, root, role, namespace):
        self.root, self.role, self.namespace = root, role, namespace
        self.kubeconfig, self.context = str(root / role), role + "-context"
        Path(self.kubeconfig).touch()
        self.velero, self.location = "velero", "bucket"
        self.objects = {}
        self.digest = HASH
        self.readers = []
        self.driver = True
        self.reject_admission = False
        self.peer = None

    def storage(self):
        return json.loads((self.root / "state.json").read_text())[self.role]

    def in_namespace(self, name):
        if self.namespace == name:
            return self
        result = copy(self)
        result.namespace = name
        return result

    def get(self, kind, name=None, namespace=None, optional=False):
        if kind == "csidriver.storage.k8s.io" and self.driver:
            return {"metadata": {"name": DRIVER}}
        if kind == "backupstoragelocations.velero.io":
            return {"spec": {"provider": "aws", "objectStorage": {"bucket": "example"}},
                    "status": {"phase": "Available"}}
        if kind in ("pv", "pvc", "namespace"):
            key = kind + "/" + ((namespace + "/") if namespace else "") + name
            obj = self.storage().get(key)
        else:
            obj = self.objects.get((kind, name))
        if obj is None and not optional:
            raise Problem(f"Missing fixture {kind}/{name}")
        return deepcopy(obj)

    def items(self, kinds, namespace=None):
        if kinds in ("pv", "namespace"):
            return [v for k, v in self.storage().items() if k.startswith(kinds + "/")]
        if kinds == "volumesnapshotclasses.snapshot.storage.k8s.io":
            return [{"metadata": {"name": "rollback"}, "driver": "csi.vsphere.vmware.com"}]
        if kinds == "volumeattachments.storage.k8s.io":
            return []
        if kinds == "pvc":
            return [v for k, v in self.storage().items() if k.startswith(f"pvc/{namespace}/")]
        valid = {"Deployment", "StatefulSet", "Pod"} if kinds == discovery.WORKLOADS else {"Deployment"}
        if kinds == "pod":
            valid = {"Pod"}
        return [deepcopy(v) for v in self.objects.values() if v["kind"] in valid and
                (not namespace or v["metadata"].get("namespace", self.namespace) == namespace)]

    def save(self, kind, obj):
        obj = deepcopy(obj)
        m = obj["metadata"]
        m.setdefault("uid", str(uuid.uuid4()))
        m.setdefault("resourceVersion", "1")
        self.objects[kind, m["name"]] = obj
        return deepcopy(obj)

    def cli(self, *args, data=None):
        if args == ("api-versions",):
            return "snapshot.storage.k8s.io/v1"
        if args[0] == "patch":
            obj = self.objects["deployment", args[2]]
            edits = json.loads(args[args.index("-p") + 1])
            assert [e["value"] for e in edits[:2]] == [obj["metadata"]["uid"], obj["metadata"]["resourceVersion"]]
            replicas = edits[2]["value"]
            if len(edits) == 4:
                assert edits[3]["path"] == "/metadata/labels"
                obj["metadata"]["labels"] = edits[3]["value"]
            obj["spec"]["replicas"] = replicas
            obj["metadata"]["generation"] += 1
            obj["metadata"]["resourceVersion"] = str(int(obj["metadata"]["resourceVersion"]) + 1)
            obj["status"] = {"observedGeneration": obj["metadata"]["generation"],
                             "availableReplicas": replicas, "updatedReplicas": replicas}
            return json.dumps(obj)
        if args[0] == "logs":
            argv = self.objects["pod", args[1]]["spec"]["containers"][0]["command"]
            if argv[0] == "python3":
                assert argv[-1] == "/data"
                return subprocess.check_output([sys.executable, *argv[1:-1], self.root/(self.role+"-files")], text=True)
            return self.digest + "  -"
        if args[0] == "delete":
            name = args[2].split("/")[-1]
            obj = self.objects["pod", name]
            assert json.loads(data)["preconditions"] == {k: obj["metadata"][k] for k in ("uid", "resourceVersion")}
            del self.objects["pod", name]
            return ""
        raise AssertionError(args)

    def create(self, obj, dry=False):
        kind = obj["kind"]
        if dry:
            if self.reject_admission:
                raise Problem("storage admission rejected the probe")
            return obj
        obj = deepcopy(obj)
        if kind == "ServerStatusRequest":
            obj["status"] = {"phase": "Processed", "plugins": [
                {"kind": "RestoreItemAction", "name": "migration.vks.example/check-deployment"}]}
            return self.save("serverstatusrequests.velero.io", obj)
        if kind == "VolumeSnapshot":
            obj["status"] = {"readyToUse": True, "boundVolumeSnapshotContentName": "rollback-content"}
            return self.save("volumesnapshots.snapshot.storage.k8s.io", obj)
        if kind == "Backup":
            workload = self.objects["deployment", "orders"]
            assert workload["spec"]["replicas"] == 0
            assert obj["spec"]["labelSelector"]["matchLabels"] == {BACKUP_LABEL: workload["metadata"]["labels"][BACKUP_LABEL]}
            assert obj["spec"]["includedResources"] == ["deployments.apps"] and not obj["spec"]["snapshotVolumes"]
            obj["status"] = {"phase": "Completed", "progress": {"itemsBackedUp": 1, "totalItems": 1}}
            self.peer.save("backups.velero.io", obj)
            return self.save("backups.velero.io", obj)
        if kind == "Pod":
            assert obj["spec"]["volumes"][0]["persistentVolumeClaim"]["readOnly"]
            assert obj["spec"]["containers"][0]["volumeMounts"][0]["readOnly"]
            assert not obj["spec"]["automountServiceAccountToken"]
            self.readers.append(obj["spec"]["containers"][0]["command"][0])
            obj["status"] = {"phase": "Succeeded"}
            return self.save("pod", obj)
        if kind == "Restore":
            obj["status"] = {"phase": "Completed"}
            src_ns, dst_ns = next(iter(obj["spec"]["namespaceMapping"].items()))
            d = self.peer.get("deployment", "orders", src_ns)
            d["metadata"].update(uid=str(uuid.uuid4()), namespace=dst_ns,
                                 annotations={RUN_UID: obj["metadata"]["annotations"][RUN_UID]})
            d["metadata"]["labels"].update({"velero.io/restore-name": obj["metadata"]["name"],
                                            "velero.io/backup-name": obj["spec"]["backupName"]})
            self.save("deployment", d)
            return self.save("restores.velero.io", obj)
        raise AssertionError(kind)


def fixture_draft(cfg, req):
    # The Go controller/plugin have their own API tests. Here the data they
    # consume must have come from the Bash script's actual evidence files.
    spec = req["spec"]
    assert spec["fcdID"] == FCD
    for binding, cluster in [(spec["supervisor"], cfg.supervisor), (spec["destination"], cfg.destination)]:
        assert cluster.get("pvc", binding["pvc"], binding["namespace"])["metadata"]["uid"] == binding["pvcUID"]
        assert cluster.get("pv", binding["pv"])["metadata"]["uid"] == binding["pvUID"]
    return {"apiVersion": "velero.io/v1", "kind": "Restore", "metadata": {"name": "handoff-"+req["metadata"]["uid"],
            "namespace": cfg.destination.velero, "annotations": {RUN_UID: req["metadata"]["uid"]}},
            "spec": {"backupName": spec["backupName"],
                     "namespaceMapping": {spec["sourceNamespace"]: spec["destination"]["namespace"]}}}


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root/"state.json").write_text(json.dumps(initial_state()))
        for name, text in (("kubectl", "#!"+sys.executable+"\n"+MOCK), ("sleep", "#!/bin/sh\nexit 0\n")):
            exe = self.root/name
            exe.write_text(text)
            exe.chmod(0o755)
        environment = patch.dict(os.environ, {"MOCK_DIR": str(self.root),
                                 "PATH": str(self.root)+os.pathsep+os.environ["PATH"]})
        verifier = patch.object(workflow, "verify", fixture_draft)
        for replacement in (environment, verifier):
            replacement.start()
            self.addCleanup(replacement.stop)
        src = FixtureCluster(self.root, "src", "default")
        dst = FixtureCluster(self.root, "dst", "default")
        sup = FixtureCluster(self.root, "sup", "team")
        src.peer, dst.peer = dst, src
        def config(cluster):
            return {k: getattr(cluster, k) for k in ("kubeconfig", "context", "namespace", "velero", "location")}
        self.connections = Connections({"source": config(src), "destination": config(dst), "supervisor": config(sup),
                                        "controllerBinary": sys.executable, "supervisorStorageClass": "policy"})
        self.connections.sources["source"] = src
        self.connections.destinations["destination"] = Destination(dst, sup, "policy")
        self.route, self.cfg = self.connections.resolve(None)
        self.cfg.source.save("deployment", {"kind": "Deployment", "metadata": {"name": "orders",
             "namespace": "default", "generation": 1}, "spec": {"replicas": 2,
             "template": {"spec": {"volumes": [{"persistentVolumeClaim": {"claimName": "source-claim"}}]}}}})
        self.worker = Worker(self.connections, self.root/"journal")
        self.addCleanup(self.worker.file_lock.close)

    def approval(self, route=None, verification="file"):
        inventory = self.worker.inventory(route)
        w = inventory["workloads"][0]
        data = {"workload": w["name"], "review": w["review"], "route": inventory["route"],
                "protected": True, "snapshotClass": "rollback"}
        if verification == "file":
            # Exercise compatibility with older approvals that only carried a path.
            data.update(file="data/marker", expectedSHA256=HASH)
        elif verification:
            data["verification"] = verification
        return data

    def settled(self, run):
        deadline = time.monotonic() + 60
        while self.worker.active and time.monotonic() < deadline:
            time.sleep(.05)
        self.assertIsNone(self.worker.active)
        return json.loads(self.worker.path(run).read_text())

    def test_script_to_restore_and_separate_writer_signoff(self):
        template = self.cfg.source.get("deployment", "orders")["spec"]["template"]
        run = self.worker.start(self.approval())["id"]
        r = self.settled(run)
        self.assertEqual(r["state"], "ready", r)
        self.assertEqual(r["destinationSHA256"], r["sourceSHA256"])
        self.assertEqual(self.cfg.destination.get("deployment", "orders")["spec"]["replicas"], 0)
        self.assertTrue((self.worker.path(run).parent/"disk/source-pv-retained.json").is_file())
        self.assertEqual(self.cfg.source.get("pv", "source-pv")["status"]["phase"], "Released")
        self.assertEqual(self.cfg.source.get("deployment", "orders")["spec"]["template"], template)
        self.worker.activate(run, {"signedOff": True})
        self.assertEqual(self.settled(run)["state"], "complete")
        self.assertEqual(self.cfg.destination.get("deployment", "orders")["spec"]["replicas"], 2)

    def test_selected_namespace_and_no_content_check_survive_restart(self):
        chosen = dict(self.route, destinationNamespace="team")
        run = self.worker.start(self.approval(chosen, verification=None))["id"]
        plan = self.settled(run)
        self.assertEqual(plan["state"], "ready", plan)
        self.assertEqual(plan["route"], chosen)
        self.assertEqual(plan["verification"], "none")
        self.assertTrue(plan["bindingVerified"])
        self.assertNotIn("sourceSHA256", plan)
        self.assertEqual(self.cfg.source.readers + self.cfg.destination.readers, [])
        self.assertEqual(self.cfg.destination.get("deployment", "orders")["metadata"]["namespace"], "team")
        self.worker.file_lock.close()
        self.worker = Worker(self.connections, self.root/"journal")
        self.addCleanup(self.worker.file_lock.close)
        self.worker.activate(run, {"signedOff": True, "route": self.route})
        self.assertEqual(self.settled(run)["state"], "complete")

    def sample_run(self, different=False):
        for side in ("src", "dst"):
            directory = self.root/(side + "-files")
            directory.mkdir()
            (directory/"no-operator-supplied-path").write_bytes(b"changed" if side == "dst" and different else b"example")
        return self.settled(self.worker.start(self.approval(verification="sample"))["id"])

    def test_automatic_sample_reads_actual_program_through_each_reader(self):
        plan = self.sample_run()
        self.assertEqual(plan["state"], "ready", plan)
        self.assertNotIn("file", plan)
        self.assertEqual(plan["sourceSample"], sample.fingerprint(self.root/"src-files"))
        self.assertEqual(plan["sourceSample"], plan["destinationSample"])
        self.assertEqual((plan["sourceSample"]["bytes"], plan["sourceSample"]["files"]), (7, 1))
        self.assertEqual(self.cfg.source.readers + self.cfg.destination.readers, ["python3", "python3"])

    def test_sample_difference_stops_before_restore(self):
        plan = self.sample_run(different=True)
        self.assertEqual((plan["state"], plan["stage"]), ("review", "Sampling destination files"))
        self.assertNotEqual(plan["sourceSample"], plan["destinationSample"])
        self.assertIsNone(self.cfg.destination.get("deployment", "orders", optional=True))

    def test_verification_options_do_not_silently_discard_input(self):
        for data in ({"expectedSHA256": HASH}, {"verification": "sample", "file": "marker"},
                     {"verification": "file"}, {"verification": "file", "file": "../escape"},
                     {"file": "marker", "expectedSHA256": "bad"}, {"verification": "unknown"}):
            with self.subTest(data=data), self.assertRaises(Problem):
                operations.verification_options(data)
        self.assertEqual(operations.verification_options({"file": ""}), {"verification": "none"})
        self.assertEqual(operations.verification_options({"file": "marker"})["expectedSHA256"], "")

    def test_choices_probe_csi_volumes_and_active_vks_namespaces(self):
        state = initial_state()
        for name, changes in (("released", {"phase": "Released"}), ("guest", {"handle": "supervisor-pvc"}),
                              ("unrelated", {"driver": "other"}), ("block", {"mode": "Block"}),
                              ("second", {"namespace": "sales"})):
            pv = deepcopy(state["src"]["pv/source-pv"])
            pv["metadata"]["name"] = name
            pv["status"]["phase"] = changes.get("phase", "Bound")
            pv["spec"]["volumeMode"] = changes.get("mode", "Filesystem")
            pv["spec"]["csi"].update(driver=changes.get("driver", DRIVER), volumeHandle=changes.get("handle", FCD))
            pv["spec"]["claimRef"]["namespace"] = changes.get("namespace", "default")
            state["src"]["pv/"+name] = pv
        state["dst"]["namespace/team"]["metadata"]["deletionTimestamp"] = "today"
        (self.root/"state.json").write_text(json.dumps(state))
        no_driver = copy(self.cfg.source)
        no_driver.driver = False
        self.connections.sources["other"] = no_driver
        options = self.connections.choices()
        source, other = options["sources"]
        self.assertEqual(source["namespaces"], [{"name": "default", "volumes": 1}, {"name": "sales", "volumes": 1}])
        self.assertEqual(other["namespaces"], [])
        self.assertIn("no active", other["notices"][0])
        self.assertEqual(options["destinations"][0]["namespaces"], ["default", "kube-system"])
        self.assertNotIn("kubeconfig", json.dumps(options))

    def test_namespace_restricted_profiles_and_supervisor_mode(self):
        src, dst = self.cfg.source, self.cfg.destination
        target = self.connections.destinations["destination"]
        claims = src.items("pvc", "default")
        with patch.object(src, "items", side_effect=[Problem("Forbidden"), claims]):
            choice = source_choice("src", src)
        self.assertEqual(choice["namespaces"], [{"name": "default", "volumes": 1}])
        self.assertTrue(choice["notices"])
        with patch.object(dst, "items", side_effect=Problem("Forbidden")):
            self.assertEqual(destination_choice("dst", target, "local")["namespaces"], ["default"])
        self.connections.mode = "supervisor"
        self.assertEqual(destination_choice("dst", target, "supervisor")["namespaces"], ["default"])
        with self.assertRaisesRegex(Problem, "watched"):
            self.connections.resolve(dict(self.route, destinationNamespace="team"))

    def test_expired_supervisor_allows_source_review_but_cannot_approve(self):
        approval = self.approval(verification=None)
        with patch.object(self.cfg.supervisor, "get", side_effect=Problem("authentication required")):
            inventory = self.worker.inventory(self.route)
            self.assertIn("supervisor context", inventory["routeBlockers"][0])
            self.assertEqual(inventory["workloads"][0]["name"], "orders")
            self.assertIsNone(inventory["workloads"][0]["review"])
            with self.assertRaisesRegex(Problem, "authentication required"):
                self.worker.start(approval)
        with self.assertRaisesRegex(Problem, "discovery changed"):
            self.worker.start(dict(approval, review=None))
        self.assertEqual(self.worker.history(), [])

    def test_review_is_bound_to_profile_namespace_and_storage_policy(self):
        approved = self.approval()
        target = self.connections.destinations["destination"]
        self.connections.destinations["another"] = target
        for changes in ({"destination": "another"}, {"destinationNamespace": "team"}, {"source": "/tmp/source"},
                        {"sourceNamespace": "--context"}, {"kubeconfig": "/untrusted"}):
            with self.subTest(changes=changes), self.assertRaises(Problem):
                self.worker.start(dict(approved, route=dict(self.route, **changes)))
        self.connections.destinations["destination"] = Destination(target.vks, target.supervisor, "other-policy")
        with self.assertRaisesRegex(Problem, "discovery changed"):
            self.worker.start(approved)
        self.assertEqual(self.worker.history(), [])

    def test_previous_journal_can_sign_off_using_named_profiles(self):
        run = self.worker.start(self.approval())["id"]
        plan = self.settled(run)
        self.assertEqual(plan["state"], "ready", plan)
        for field in ("route", "endpoints", "verification", "bindingVerified"):
            plan.pop(field)
        self.worker.path(run).write_text(json.dumps(plan))
        self.connections.legacy = False
        self.connections.sources["renamed"] = self.connections.sources.pop("source")
        self.connections.destinations["vks"] = self.connections.destinations.pop("destination")
        self.worker.activate(run, {"signedOff": True})
        self.assertEqual(self.settled(run)["state"], "complete")

    def test_source_admission_failure_preserves_replicas_and_claim(self):
        self.cfg.supervisor.reject_admission = True
        self.assertIn("Supervisor admission for orders", self.worker.inventory()["notices"][0])
        run = self.worker.start(self.approval())["id"]
        r = self.settled(run)
        self.assertEqual((r["state"], r["stage"]), ("review", "Preflight"))
        self.assertEqual(self.cfg.source.get("deployment", "orders")["spec"]["replicas"], 2)
        self.assertIsNotNone(self.cfg.source.get("pvc", "source-claim", "default"))
        self.assertFalse((self.root/"calls.jsonl").exists())

    def test_failed_checksum_leaves_evidence_without_restoring(self):
        self.cfg.destination.digest = "0"*64
        run = self.worker.start(self.approval())["id"]
        self.assertEqual(self.settled(run)["stage"], "Reading destination checksum")
        self.assertIsNone(self.cfg.destination.get("deployment", "orders", optional=True))
        self.assertTrue((self.worker.path(run).parent/"disk/source-pvc.json").exists())
        with self.assertRaises(Problem):
            self.worker.activate(run, {"signedOff": True})

    def test_stale_selection_or_missing_protection_is_read_only(self):
        reviewed = self.approval()
        for change in ({"review": "stale"}, {"protected": False}):
            with self.subTest(change=change), self.assertRaises(Problem):
                self.worker.start(dict(reviewed, **change))
        self.cfg.source.objects["deployment", "orders"]["metadata"]["uid"] = str(uuid.uuid4())
        with self.assertRaises(Problem):
            self.worker.start(reviewed)
        self.assertEqual(self.worker.history(), [])

    def test_disk_identity_comes_from_reviewed_discovery(self):
        reviewed = self.approval()
        state_path = self.root / "state.json"
        state = json.loads(state_path.read_text())
        replacement = str(uuid.uuid4())
        state["src"]["pv/source-pv"]["spec"]["csi"]["volumeHandle"] = replacement
        state_path.write_text(json.dumps(state))
        with self.assertRaisesRegex(Problem, "discovery changed"):
            self.worker.start(reviewed)
        self.assertEqual(self.worker.history(), [])

        # An older browser can still send identifier fields. Only the new scan
        # supplies the disk and claim for the journal and the cutover script.
        self.cfg.supervisor.reject_admission = True
        run = self.worker.start(dict(self.approval(), fcd=FCD, pvcUID="obsolete"))["id"]
        plan = self.settled(run)
        self.assertEqual(plan["approvedFCD"], replacement)
        self.assertEqual(plan["approvedPVC"], state["src"]["pvc/default/source-claim"]["metadata"]["uid"])

    def test_discovery_reports_other_consumers(self):
        self.cfg.source.save("pod", {"kind": "Pod", "metadata": {"name": "extra-writer"}, "spec": {
            "volumes": [{"persistentVolumeClaim": {"claimName": "source-claim"}}]}})
        w = self.worker.inventory()["workloads"][0]
        self.assertIn("Pod/extra-writer", " ".join(w["blockers"]))

    def test_missing_filesystem_and_required_snapshot_are_reviewed(self):
        disk_state = json.loads((self.root / "state.json").read_text())
        del disk_state["src"]["pv/source-pv"]["spec"]["csi"]["fsType"]
        (self.root / "state.json").write_text(json.dumps(disk_state))
        approval = self.approval()
        with self.assertRaisesRegex(Problem, "actual filesystem"):
            self.worker.start(approval)
        with self.assertRaisesRegex(Problem, "snapshot class"):
            self.worker.start(dict(approval, filesystem="xfs", snapshotClass=""))
        self.cfg.supervisor.reject_admission = True
        run = self.worker.start(dict(approval, filesystem="xfs"))["id"]
        self.assertEqual(self.settled(run)["filesystem"], "xfs")

    def test_source_restart_blocks_destination_start(self):
        run = self.worker.start(self.approval())["id"]
        self.assertEqual(self.settled(run)["state"], "ready")
        self.cfg.source.objects["deployment", "orders"]["spec"]["replicas"] = 1
        self.worker.activate(run, {"signedOff": True})
        result = self.settled(run)
        self.assertIn("Source rollback state", result["error"])
        self.assertEqual(self.cfg.destination.get("deployment", "orders")["spec"]["replicas"], 0)

    def test_interrupted_worker_never_replays_a_cutover(self):
        run = str(uuid.uuid4())
        path = self.worker.path(run)
        path.parent.mkdir()
        path.write_text(json.dumps({"id": run, "created": "today", "stage": "Adopting FCD", "state": "running",
                                    "events": [], "approvedFCD": FCD}))
        self.worker.file_lock.close()
        reopened = Worker(self.connections, self.root/"journal")
        self.addCleanup(reopened.file_lock.close)
        self.assertEqual(reopened.history()[0]["state"], "review")
        with self.assertRaises(Problem):
            reopened.start(self.approval())
        self.assertFalse((self.root/"calls.jsonl").exists())


class SampleTest(unittest.TestCase):
    def test_digest_is_repeatable_bounded_and_sensitive_to_sampled_bytes(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            source, target = root/"a", root/"b"
            for directory, order in ((source, range(10)), (target, reversed(range(10)))):
                directory.mkdir()
                for index in order:
                    (directory/str(index)).write_bytes(bytes([index]) * 32768)
                (directory/"00-symlink").symlink_to(root)
                os.mkfifo(directory/"01-fifo")
            before = sample.fingerprint(source)
            self.assertEqual((before["files"], before["bytes"]), (8, 96 * 1024))
            self.assertEqual(before, sample.fingerprint(target))
            with (target/"0").open("r+b") as data:
                data.seek(8192)  # Outside the leading, middle and trailing regions.
                data.write(b"X")
            self.assertEqual(before, sample.fingerprint(target))
            with (target/"0").open("r+b") as data:
                data.seek(16384)
                data.write(b"X")
            self.assertNotEqual(before["sha256"], sample.fingerprint(target)["sha256"])

    def test_empty_or_over_budget_tree_never_produces_a_matching_empty_digest(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root/"empty").touch()
            with self.assertRaisesRegex(ValueError, "No readable"):
                sample.fingerprint(root)
            (root/"subdirectory").mkdir()
            (root/"subdirectory"/"odd\nname").write_bytes(b"one")
            self.assertEqual(sample.fingerprint(root)["bytes"], 3)
            with patch.object(sample, "MAX_ENTRIES", 2), self.assertRaisesRegex(ValueError, "budget"):
                sample.fingerprint(root)


class ProfileTest(unittest.TestCase):
    def test_named_profiles_choose_their_own_supervisor_and_storage_policy(self):
        data = json.loads((METHOD/"prototype/console/example.json").read_text())
        data["controllerBinary"] = sys.executable
        data["sources"]["second"] = dict(data["sources"]["vanilla-lab"], context="source-two")
        target = deepcopy(data["destinations"]["vks-lab"])
        target["supervisor"].update(context="other-supervisor", namespace="other-host")
        target["supervisorStorageClass"] = "policy-two"
        data["destinations"]["second"] = target
        connections = Connections(data)
        route = {"source": "second", "sourceNamespace": "app", "destination": "second", "destinationNamespace": "restore"}
        _, selected = connections.resolve(route)
        self.assertEqual((selected.source.context, selected.source.namespace), ("source-two", "app"))
        self.assertEqual((selected.supervisor.context, selected.supervisor.namespace), ("other-supervisor", "other-host"))
        self.assertEqual((selected.destination.namespace, selected.policy), ("restore", "policy-two"))
        self.assertEqual(connections.destinations["second"].vks.namespace, "orders-restored")
        with self.assertRaises(Problem):
            connections.resolve(None)

    def test_source_file_reloads_contexts_and_excludes_its_registered_vks_context(self):
        data = json.loads((METHOD/"prototype/console/example.json").read_text())
        data["controllerBinary"] = sys.executable
        data["sources"]["vanilla-lab"]["kubeconfig"] = data["destinations"]["vks-lab"]["vks"]["kubeconfig"]
        connections = Connections(data)
        route = {"source": "vanilla-lab@admin@east", "sourceNamespace": "orders",
                 "destination": "vks-lab", "destinationNamespace": "recovery"}
        with patch("console.connections.command", return_value="orders-vks\nadmin@east\nwest\n") as listing:
            found, unavailable = connections.all_sources()
            self.assertEqual(list(found), ["vanilla-lab@admin@east", "vanilla-lab@west"])
            self.assertFalse(unavailable)
            self.assertEqual(connections.resolve(route)[1].source.context, "admin@east")
            self.assertEqual(listing.call_args.args[0][-4:], ["config", "get-contexts", "-o", "name"])
        with patch("console.connections.command", return_value="west\n"), self.assertRaisesRegex(Problem, "unavailable"):
            connections.resolve(route)


if __name__ == "__main__":
    unittest.main()
