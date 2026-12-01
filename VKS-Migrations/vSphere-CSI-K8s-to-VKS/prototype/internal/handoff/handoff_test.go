package handoff

import (
	"context"
	"testing"

	api "github.com/vmware-tanzu/velero/pkg/apis/velero/v1"
	plugin "github.com/vmware-tanzu/velero/pkg/plugin/velero"
	core "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	dynfake "k8s.io/client-go/dynamic/fake"
	"k8s.io/client-go/kubernetes/fake"
)

const runID = "31aeb7ac-b4b4-4eb0-9043-10aab481681b"

func fixture() Spec {
	return Spec{
		SourceNamespace: "source",
		Deployment:      "orders",
		BackupName:      "app-backup",
		FCDID:           "4f8b8437-4803-427a-a7a5-82ee7e7a2bfc",
		Filesystem:      "ext4",
		Capacity:        "1Gi",
		Supervisor:      Binding{"supervisor", "hosting", "super-claim", "s-pvc-uid", "super-pv", "s-pv-uid"},
		Destination:     Binding{"vks", "target", "data", "v-pvc-uid", "vks-pv", "v-pv-uid"},
	}
}

func cluster(b Binding, handle string) *fake.Clientset {
	ref := &core.ObjectReference{Name: b.PVC, Namespace: b.Namespace, UID: types.UID(b.PVCUID)}
	modes := []core.PersistentVolumeAccessMode{core.ReadWriteOnce}
	ns := &core.Namespace{
		ObjectMeta: meta.ObjectMeta{Name: "kube-system", UID: types.UID(b.ClusterUID)},
	}
	claim := &core.PersistentVolumeClaim{
		ObjectMeta: meta.ObjectMeta{Name: b.PVC, Namespace: b.Namespace, UID: ref.UID},
		Spec:       core.PersistentVolumeClaimSpec{VolumeName: b.PV, AccessModes: modes},
		Status:     core.PersistentVolumeClaimStatus{Phase: core.ClaimBound},
	}
	volume := &core.PersistentVolume{
		ObjectMeta: meta.ObjectMeta{Name: b.PV, UID: types.UID(b.PVUID)},
		Spec: core.PersistentVolumeSpec{
			ClaimRef:                      ref,
			AccessModes:                   modes,
			Capacity:                      core.ResourceList{core.ResourceStorage: resource.MustParse("1024Mi")},
			PersistentVolumeReclaimPolicy: core.PersistentVolumeReclaimRetain,
			PersistentVolumeSource: core.PersistentVolumeSource{
				CSI: &core.CSIPersistentVolumeSource{Driver: Driver, VolumeHandle: handle, FSType: "ext4"},
			},
		},
		Status: core.PersistentVolumeStatus{Phase: core.VolumeBound},
	}
	return fake.NewSimpleClientset(ns, claim, volume)
}

func deployment() *unstructured.Unstructured {
	volume := map[string]any{"name": "data", "persistentVolumeClaim": map[string]any{"claimName": "data"}}
	return &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "apps/v1",
		"kind":       "Deployment",
		"metadata": map[string]any{
			"name": "orders", "namespace": "source", "labels": map[string]any{WorkloadLabel: "orders"},
		},
		"spec": map[string]any{
			"replicas": int64(2),
			"template": map[string]any{"spec": map[string]any{"volumes": []any{volume}}},
		},
	}}
}

func TestReconciliationAndLateReplacement(t *testing.T) {
	ctx := context.Background()
	s := fixture()
	super, guest := cluster(s.Supervisor, s.FCDID), cluster(s.Destination, s.Supervisor.PVC)
	spec, err := runtime.DefaultUnstructuredConverter.ToUnstructured(&s)
	if err != nil {
		t.Fatal(err)
	}
	obj := &unstructured.Unstructured{Object: map[string]any{"apiVersion": "migration.vks.example/v1alpha1", "kind": "FCDHandoff", "spec": spec}}
	obj.SetUID(runID)
	obj.SetName("orders-handoff")
	obj.SetNamespace(s.Supervisor.Namespace)
	obj.SetGeneration(1)
	dyn := dynfake.NewSimpleDynamicClient(runtime.NewScheme(), obj)
	requests := dyn.Resource(Requests).Namespace(obj.GetNamespace())

	reconcile := func() map[string]any {
		t.Helper()
		current, err := requests.Get(ctx, obj.GetName(), meta.GetOptions{})
		if err != nil {
			t.Fatal(err)
		}
		if err := Reconcile(ctx, requests, current, super.CoreV1(), guest.CoreV1(), s.Destination.Namespace, "velero"); err != nil {
			t.Fatal(err)
		}
		current, err = requests.Get(ctx, obj.GetName(), meta.GetOptions{})
		if err != nil {
			t.Fatal(err)
		}
		return current.Object["status"].(map[string]any)
	}
	status := reconcile()
	if status["phase"] != "Prepared" {
		t.Fatalf("unexpected status %v", status)
	}
	var restore api.Restore
	if err := runtime.DefaultUnstructuredConverter.FromUnstructured(status["restore"].(map[string]any), &restore); err != nil {
		t.Fatal(err)
	}
	dyn.ClearActions()
	reconcile()
	for _, action := range dyn.Actions() {
		if action.GetVerb() != "get" {
			t.Fatalf("unchanged handoff wrote %v", action)
		}
	}
	item := deployment()
	input := &plugin.RestoreItemActionExecuteInput{Restore: &restore, Item: item, ItemFromBackup: item}
	out, err := CheckDeployment(ctx, guest.CoreV1(), input)
	if err != nil {
		t.Fatal(err)
	}
	replicas, _, _ := unstructured.NestedInt64(out.UpdatedItem.UnstructuredContent(), "spec", "replicas")
	if replicas != 0 || out.UpdatedItem.(*unstructured.Unstructured).GetAnnotations()[RunAnnotation] != runID {
		t.Fatal("expected suspended Deployment with run identity")
	}
	b := s.Destination
	claims := guest.CoreV1().PersistentVolumeClaims(b.Namespace)
	pvc, err := claims.Get(ctx, b.PVC, meta.GetOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if err := claims.Delete(ctx, b.PVC, meta.DeleteOptions{}); err != nil {
		t.Fatal(err)
	}
	pvc.UID = "replacement"
	if _, err := claims.Create(ctx, pvc, meta.CreateOptions{}); err != nil {
		t.Fatal(err)
	}

	if _, err := CheckDeployment(ctx, guest.CoreV1(), input); err == nil {
		t.Fatal("stale draft accepted a replacement PVC")
	}
	status = reconcile()
	if status["phase"] != "Blocked" || status["restore"] != nil {
		t.Fatalf("stale draft remained available: %v", status)
	}
}

func TestSupervisorMatchesOriginalDisk(t *testing.T) {
	s := fixture()
	if err := s.VerifySupervisor(context.Background(), cluster(s.Supervisor, "different-disk").CoreV1()); err == nil {
		t.Fatal("wrong FCD accepted")
	}
}

func TestConsoleBackupSelectsOnlyTheApprovedRun(t *testing.T) {
	s := fixture()
	s.BackupRunUID = "e2515051-38eb-4f82-a618-b94cf5920ffc"
	restore, err := Draft(s, runID, "velero")
	if err != nil {
		t.Fatal(err)
	}
	if got := restore.Spec.LabelSelector.MatchLabels; len(got) != 1 || got[BackupRunLabel] != s.BackupRunUID {
		t.Fatalf("unexpected backup selector %v", got)
	}
	item := deployment()
	item.SetLabels(map[string]string{BackupRunLabel: s.BackupRunUID})
	in := &plugin.RestoreItemActionExecuteInput{Restore: restore, Item: item, ItemFromBackup: item}
	guest := cluster(s.Destination, s.Supervisor.PVC)
	if _, err := CheckDeployment(context.Background(), guest.CoreV1(), in); err != nil {
		t.Fatal(err)
	}
	item.SetLabels(map[string]string{BackupRunLabel: runID})
	if _, err := CheckDeployment(context.Background(), guest.CoreV1(), in); err == nil {
		t.Fatal("accepted a Deployment from a different backup run")
	}
}

func TestPluginScope(t *testing.T) {
	s := fixture()
	item := deployment()
	in := &plugin.RestoreItemActionExecuteInput{Restore: &api.Restore{}, Item: item}
	out, err := CheckDeployment(context.Background(), nil, in)
	if err != nil || out.UpdatedItem != item {
		t.Fatal("unmarked restore was changed")
	}
	in.Restore.Annotations = map[string]string{RunAnnotation: runID}
	if _, err := CheckDeployment(context.Background(), nil, in); err == nil {
		t.Fatal("partial contract accepted")
	}
	in.Restore, err = Draft(s, runID, "velero")
	if err != nil {
		t.Fatal(err)
	}
	in.Restore.Spec.NamespaceMapping[s.SourceNamespace] = "other"
	if _, err := CheckDeployment(context.Background(), nil, in); err == nil {
		t.Fatal("changed namespace mapping accepted")
	}
	in.Restore.Spec.NamespaceMapping[s.SourceNamespace] = s.Destination.Namespace
	err = unstructured.SetNestedSlice(item.Object, []any{map[string]any{"name": "other", "persistentVolumeClaim": map[string]any{"claimName": "another"}}}, "spec", "template", "spec", "volumes")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := CheckDeployment(context.Background(), nil, in); err == nil {
		t.Fatal("unverified workload claim accepted")
	}
}
