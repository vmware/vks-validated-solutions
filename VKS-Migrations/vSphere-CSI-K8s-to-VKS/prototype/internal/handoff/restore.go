package handoff

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"slices"

	api "github.com/vmware-tanzu/velero/pkg/apis/velero/v1"
	plugin "github.com/vmware-tanzu/velero/pkg/plugin/velero"
	apps "k8s.io/api/apps/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	client "k8s.io/client-go/kubernetes/typed/core/v1"
)

const (
	RunAnnotation     = "migration.vks.example/run-uid"
	BindingAnnotation = "migration.vks.example/binding"
	WorkloadLabel     = "app.kubernetes.io/name"
	BackupRunLabel    = "migration.vks.example/backup-run"
)

// Manual handoffs keep the original application label. The console labels only
// Deployment metadata, so it can select one workload without changing Pod selectors.
func (s Spec) workloadSelector() map[string]string {
	if s.BackupRunUID != "" {
		return map[string]string{BackupRunLabel: s.BackupRunUID}
	}
	return map[string]string{WorkloadLabel: s.Deployment}
}

func Draft(s Spec, runUID, veleroNamespace string) (*api.Restore, error) {
	if err := s.Validate(); err != nil {
		return nil, err
	}
	if !uuid.MatchString(runUID) {
		return nil, fmt.Errorf("invalid migration request UID")
	}
	contract, err := json.Marshal(s)
	if err != nil {
		return nil, err
	}
	disabled := false
	return &api.Restore{
		TypeMeta: meta.TypeMeta{APIVersion: "velero.io/v1", Kind: "Restore"},
		ObjectMeta: meta.ObjectMeta{
			Name:        "handoff-" + runUID,
			Namespace:   veleroNamespace,
			Annotations: map[string]string{RunAnnotation: runUID, BindingAnnotation: string(contract)},
		},
		Spec: api.RestoreSpec{
			BackupName:              s.BackupName,
			IncludedNamespaces:      []string{s.SourceNamespace},
			NamespaceMapping:        map[string]string{s.SourceNamespace: s.Destination.Namespace},
			IncludedResources:       []string{"deployments.apps"},
			IncludeClusterResources: &disabled,
			RestorePVs:              &disabled,
			LabelSelector:           &meta.LabelSelector{MatchLabels: s.workloadSelector()},
		},
	}, nil
}

// CheckDeployment operates on the item before Velero applies namespace remapping.
func CheckDeployment(ctx context.Context, kube client.CoreV1Interface, input *plugin.RestoreItemActionExecuteInput) (*plugin.RestoreItemActionExecuteOutput, error) {
	restore := input.Restore
	run, marked := restore.Annotations[RunAnnotation]
	raw, hasBinding := restore.Annotations[BindingAnnotation]
	if !marked && !hasBinding {
		return plugin.NewRestoreItemActionExecuteOutput(input.Item), nil
	}

	var s Spec
	if !uuid.MatchString(run) || json.Unmarshal([]byte(raw), &s) != nil {
		return nil, fmt.Errorf("incomplete migration annotations")
	}
	if err := s.Validate(); err != nil {
		return nil, err
	}
	spec := restore.Spec
	if spec.BackupName != s.BackupName || !slices.Equal(spec.IncludedNamespaces, []string{s.SourceNamespace}) ||
		!maps.Equal(spec.NamespaceMapping, map[string]string{s.SourceNamespace: s.Destination.Namespace}) ||
		!slices.Equal(spec.IncludedResources, []string{"deployments.apps"}) ||
		spec.LabelSelector == nil || len(spec.LabelSelector.MatchExpressions) != 0 ||
		!maps.Equal(spec.LabelSelector.MatchLabels, s.workloadSelector()) || spec.ResourceModifier != nil || spec.ExistingResourcePolicy == api.PolicyTypeUpdate {
		return nil, fmt.Errorf("restore scope differs from the prepared migration")
	}

	var d apps.Deployment
	if err := runtime.DefaultUnstructuredConverter.FromUnstructured(input.Item.UnstructuredContent(), &d); err != nil {
		return nil, err
	}
	if d.Name != s.Deployment || d.Namespace != s.SourceNamespace {
		return nil, fmt.Errorf("unexpected workload %s/%s in migration restore", d.Namespace, d.Name)
	}
	for key, expected := range s.workloadSelector() {
		if d.Labels[key] != expected {
			return nil, fmt.Errorf("Deployment does not carry the reviewed backup label")
		}
	}
	found := false
	for _, volume := range d.Spec.Template.Spec.Volumes {
		if volume.Ephemeral != nil {
			return nil, fmt.Errorf("ephemeral PVC templates are outside this prototype")
		}
		if pvc := volume.PersistentVolumeClaim; pvc != nil {
			if pvc.ClaimName != s.Destination.PVC {
				return nil, fmt.Errorf("unexpected PVC %s", pvc.ClaimName)
			}
			found = true
		}
	}
	if !found {
		return nil, fmt.Errorf("Deployment does not reference the verified claim")
	}
	if err := s.VerifyDestination(ctx, kube); err != nil {
		return nil, err
	}

	item := &unstructured.Unstructured{Object: input.Item.DeepCopyObject().(runtime.Unstructured).UnstructuredContent()}
	if err := unstructured.SetNestedField(item.Object, int64(0), "spec", "replicas"); err != nil {
		return nil, err
	}
	annotations := item.GetAnnotations()
	if annotations == nil {
		annotations = map[string]string{}
	}
	annotations[RunAnnotation] = run
	item.SetAnnotations(annotations)
	return plugin.NewRestoreItemActionExecuteOutput(item), nil
}
