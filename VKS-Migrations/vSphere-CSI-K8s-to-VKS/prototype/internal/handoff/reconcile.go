package handoff

import (
	"context"
	"fmt"
	"reflect"

	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/client-go/dynamic"
	client "k8s.io/client-go/kubernetes/typed/core/v1"
)

var Requests = schema.GroupVersionResource{Group: "migration.vks.example", Version: "v1alpha1", Resource: "fcdhandoffs"}

// Reconcile records a restore draft only while both live bindings match the
// operator's evidence. UpdateStatus carries the listed object's resourceVersion.
func Reconcile(ctx context.Context, requests dynamic.ResourceInterface, obj *unstructured.Unstructured, supervisor, destination client.CoreV1Interface, targetNamespace, veleroNamespace string) error {
	if obj.GetDeletionTimestamp() != nil {
		return nil
	}
	status := map[string]any{"observedGeneration": obj.GetGeneration()}
	draft, err := Prepare(ctx, obj, supervisor, destination, targetNamespace, veleroNamespace)
	if err != nil {
		status["phase"] = "Blocked"
		status["message"] = err.Error()
	} else {
		status["phase"] = "Prepared"
		status["restore"] = draft
	}
	if reflect.DeepEqual(obj.Object["status"], status) {
		return nil
	}
	updated := obj.DeepCopy()
	updated.Object["status"] = status
	_, err = requests.UpdateStatus(ctx, updated, meta.UpdateOptions{})
	return err
}

// Prepare uses fresh reads of both storage chains. The service controller and
// the one-shot workstation verifier must make the same decision for a run.
func Prepare(ctx context.Context, obj *unstructured.Unstructured, supervisor, destination client.CoreV1Interface, targetNamespace, veleroNamespace string) (map[string]any, error) {
	raw, ok, err := unstructured.NestedMap(obj.Object, "spec")
	if err != nil || !ok {
		return nil, fmt.Errorf("missing handoff spec")
	}
	var s Spec
	if err := runtime.DefaultUnstructuredConverter.FromUnstructured(raw, &s); err != nil {
		return nil, err
	}
	if s.Supervisor.Namespace != obj.GetNamespace() || s.Destination.Namespace != targetNamespace {
		return nil, fmt.Errorf("claim namespaces differ from the configured Supervisor and VKS namespaces")
	}
	draft, err := Draft(s, string(obj.GetUID()), veleroNamespace)
	if err != nil {
		return nil, err
	}
	if err := s.VerifySupervisor(ctx, supervisor); err != nil {
		return nil, fmt.Errorf("Supervisor: %w", err)
	}
	if err := s.VerifyDestination(ctx, destination); err != nil {
		return nil, fmt.Errorf("VKS: %w", err)
	}
	return runtime.DefaultUnstructuredConverter.ToUnstructured(draft)
}
