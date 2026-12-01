// Package handoff verifies a completed, single-volume FCD adoption.
package handoff

import (
	"context"
	"fmt"
	"regexp"

	core "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/validation"
	client "k8s.io/client-go/kubernetes/typed/core/v1"
)

const Driver = "csi.vsphere.vmware.com"

type Binding struct {
	ClusterUID string `json:"clusterUID"`
	Namespace  string `json:"namespace"`
	PVC        string `json:"pvc"`
	PVCUID     string `json:"pvcUID"`
	PV         string `json:"pv"`
	PVUID      string `json:"pvUID"`
}

type Spec struct {
	SourceNamespace string  `json:"sourceNamespace"`
	Deployment      string  `json:"deployment"`
	BackupName      string  `json:"backupName"`
	BackupRunUID    string  `json:"backupRunUID,omitempty"`
	FCDID           string  `json:"fcdID"`
	Filesystem      string  `json:"filesystem"`
	Capacity        string  `json:"capacity"`
	Supervisor      Binding `json:"supervisor"`
	Destination     Binding `json:"destination"`
}

var uuid = regexp.MustCompile("(?i)^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

func (s Spec) Validate() error {
	if !uuid.MatchString(s.FCDID) || s.Filesystem == "" || s.Supervisor.ClusterUID == s.Destination.ClusterUID {
		return fmt.Errorf("expected an FCD UUID, filesystem and distinct Supervisor and VKS clusters")
	}
	size, err := resource.ParseQuantity(s.Capacity)
	if err != nil || size.Sign() <= 0 {
		return fmt.Errorf("invalid volume capacity %q", s.Capacity)
	}
	for _, b := range []Binding{s.Supervisor, s.Destination} {
		if b.ClusterUID == "" || b.PVCUID == "" || b.PVUID == "" || len(validation.IsDNS1123Label(b.Namespace)) != 0 ||
			len(validation.IsDNS1123Subdomain(b.PVC)) != 0 || len(validation.IsDNS1123Subdomain(b.PV)) != 0 {
			return fmt.Errorf("incomplete or invalid cluster, namespace or binding identity")
		}
	}
	if s.BackupRunUID != "" && !uuid.MatchString(s.BackupRunUID) {
		return fmt.Errorf("invalid backup run UID")
	}
	if len(validation.IsDNS1123Label(s.SourceNamespace)) != 0 || len(validation.IsDNS1123Subdomain(s.Deployment)) != 0 || (s.BackupRunUID == "" && len(validation.IsValidLabelValue(s.Deployment)) != 0) ||
		len(validation.IsDNS1123Subdomain(s.BackupName)) != 0 {
		return fmt.Errorf("invalid source namespace, Deployment or backup name")
	}
	return nil
}

func rwoFilesystem(modes []core.PersistentVolumeAccessMode, mode *core.PersistentVolumeMode) bool {
	return len(modes) == 1 && modes[0] == core.ReadWriteOnce && (mode == nil || *mode == core.PersistentVolumeFilesystem)
}

func (s Spec) VerifySupervisor(ctx context.Context, api client.CoreV1Interface) error {
	return s.verifyBinding(ctx, api, s.Supervisor, s.FCDID, false)
}

func (s Spec) VerifyDestination(ctx context.Context, api client.CoreV1Interface) error {
	return s.verifyBinding(ctx, api, s.Destination, s.Supervisor.PVC, true)
}

func (s Spec) verifyBinding(ctx context.Context, api client.CoreV1Interface, b Binding, handle string, guest bool) error {
	cluster, err := api.Namespaces().Get(ctx, "kube-system", meta.GetOptions{})
	if err != nil {
		return fmt.Errorf("read cluster identity: %w", err)
	}
	if string(cluster.UID) != b.ClusterUID {
		return fmt.Errorf("unexpected cluster identity for %s/%s", b.Namespace, b.PVC)
	}

	claim, err := api.PersistentVolumeClaims(b.Namespace).Get(ctx, b.PVC, meta.GetOptions{})
	if err != nil {
		return fmt.Errorf("read claim: %w", err)
	}
	if string(claim.UID) != b.PVCUID || claim.DeletionTimestamp != nil || claim.Status.Phase != core.ClaimBound ||
		claim.Spec.VolumeName != b.PV || !rwoFilesystem(claim.Spec.AccessModes, claim.Spec.VolumeMode) {
		return fmt.Errorf("claim %s/%s changed identity, binding or mode", b.Namespace, b.PVC)
	}

	pv, err := api.PersistentVolumes().Get(ctx, b.PV, meta.GetOptions{})
	if err != nil {
		return fmt.Errorf("read volume: %w", err)
	}
	ref, csi := pv.Spec.ClaimRef, pv.Spec.CSI
	if string(pv.UID) != b.PVUID || pv.DeletionTimestamp != nil || pv.Status.Phase != core.VolumeBound ||
		ref == nil || ref.UID != claim.UID || ref.Namespace != b.Namespace || ref.Name != b.PVC ||
		csi == nil || csi.Driver != Driver || csi.VolumeHandle != handle {
		return fmt.Errorf("PV %s identity, claim reference or CSI handle mismatch", b.PV)
	}
	size, err := resource.ParseQuantity(s.Capacity)
	if err != nil || pv.Spec.Capacity.Storage().Cmp(size) != 0 || !rwoFilesystem(pv.Spec.AccessModes, pv.Spec.VolumeMode) ||
		(csi.FSType != "" && csi.FSType != s.Filesystem) {
		return fmt.Errorf("PV %s capacity, access mode or filesystem mismatch", b.PV)
	}
	if guest && (pv.Spec.PersistentVolumeReclaimPolicy != core.PersistentVolumeReclaimRetain || csi.FSType != s.Filesystem) {
		return fmt.Errorf("destination PV %s must retain the disk and specify the expected filesystem", b.PV)
	}
	return nil
}
