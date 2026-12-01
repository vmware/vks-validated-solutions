# Migrating vSphere CSI-based Kubernetes Workloads to VKS

## Overview

This validated solution demonstrates how to migrate a stateful workload from a Kubernetes cluster using the vSphere CSI driver—for example, OpenShift, upstream Kubernetes or TKGi—to VMware vSphere Kubernetes Service (VKS), while preserving the existing vSphere First Class Disk (FCD).

The migration has two independent paths:

1. **Application metadata** is backed up and restored with Velero.
2. **Persistent storage** is adopted into the destination Supervisor with `CnsRegisterVolume`, then exposed to the destination VKS cluster through a statically defined PersistentVolume and PersistentVolumeClaim.

The application data is not copied. The same FCD is detached from the source cluster and registered for use through the VKS storage hierarchy.

> [!CAUTION]
> This procedure transfers ownership of an existing FCD. Quiesce the application, protect the volume, confirm that it is detached from the source cluster and rehearse rollback before using the procedure with production data.

## Repository contents

For a single Deployment and PVC, use the vSphere Client plug-in if the Supervisor Service is installed, or run the operator console on a workstation. Both use the same guarded storage script and Velero restore workflow. For a manual migration, start with the kubeconfig guide and follow the storage walkthrough.

| File | Purpose |
|---|---|
| [0. Obtain kubeconfigs](examples/0-obtain-kubeconfigs.md) | Verify source, Supervisor and VKS access |
| [1. OpenShift to VKS using FCD adoption](examples/1-OCP-VKS-migration-example.md) | Detailed migration walkthrough |
| [2. Migrate with the operator console](examples/2-migration-console.md) | Select source and destination, discover CSI workloads and adopt the disk with optional content verification before the Velero restore |
| [3. Test operator SSO](examples/3-test-operator-sso.md) | Discover VKS storage and register a disposable FCD using Supervisor and VKS sessions without kubeconfigs |
| [4. Migrate from the vSphere Client](examples/4-vsphere-client-plugin.md) | Pair an SSO session, discover workloads on an enrolled source, review the cutover and sign off on the destination |
| [scripts/zero-copy-migration-poc-script.sh](scripts/zero-copy-migration-poc-script.sh) | Guarded FCD adoption; see [usage and validation](scripts/README.md). Metadata migration remains in the walkthrough |
| [quick-s3-endpoint-for-testing.md](quick-s3-endpoint-for-testing.md) | Temporary S3-compatible endpoint for Velero lab testing |
| [Supervisor Service and Velero plugin prototype](prototype/README.md) | Verify a completed FCD adoption and prepare a single-Deployment restore |

## When to use this approach

Use this workflow when:

- The source PV is provisioned by `csi.vsphere.vmware.com`.
- The source and destination use the same vCenter-managed FCD, or the FCD has already been migrated into the destination vCenter.
- The destination Supervisor supports the `CnsRegisterVolume` custom resource.
- A maintenance window is available to stop writes and detach the volume from the source cluster.
- Reusing the existing disk is preferable to copying the filesystem into a newly provisioned destination volume.

This workflow is not suitable when the source volume must remain mounted and writable during migration, when the destination cannot access the FCD, or when storage transformation requires a filesystem-level copy.

## Storage architecture

### Source Kubernetes cluster

In a conventional vSphere CSI cluster, the PV's CSI `volumeHandle` directly identifies the backing FCD:

```mermaid
flowchart TB
    SRC_PVC[Source PVC] --> SRC_PV[Source PV]
    SRC_PV -->|spec.csi.volumeHandle = FCD UUID| FCD[(vSphere First Class Disk)]
```

### Destination VKS cluster

VKS uses a para-virtualised storage path. The VKS PV refers to a Supervisor PVC; the corresponding Supervisor PV refers to the FCD:

```mermaid
flowchart TB
    VKS_PVC[VKS PVC] --> VKS_PV[VKS PV]
    VKS_PV -->|volumeHandle = Supervisor PVC name| SUP_PVC[Supervisor PVC]
    SUP_PVC --> SUP_PV[Supervisor PV]
    SUP_PV -->|volumeHandle = FCD UUID| FCD[(vSphere First Class Disk)]
```

`CnsRegisterVolume` reconstructs the Supervisor portion of this chain around the existing FCD.

## Migration architecture

The manifest and storage paths are deliberately separated:

```mermaid
flowchart LR
    subgraph Source[Source Kubernetes cluster]
        APP[Application resources]
        PVC[PVC and PV]
    end

    subgraph Metadata[Manifest path]
        BACKUP[Velero backup\nexclude volume data]
        RESTORE[Velero restore\nexclude destination PVC]
    end

    subgraph Storage[Storage adoption path]
        RETAIN[Set source PV to Retain]
        DETACH[Stop workload and detach FCD]
        REGISTER[CnsRegisterVolume]
        STATIC[Create static VKS PV and PVC]
    end

    subgraph Destination[Destination VKS]
        DEST_APP[Restored application resources]
        DEST_PVC[Adopted PVC]
    end

    APP --> BACKUP --> RESTORE --> DEST_APP
    PVC --> RETAIN --> DETACH --> REGISTER --> STATIC --> DEST_PVC
    DEST_PVC --> DEST_APP
```

The two paths converge when the restored workload mounts the statically created destination PVC.

## Migration phases

### 1. Discover and validate

Identify the source namespace, PVC, PV, FCD UUID, capacity, access mode, volume mode, filesystem type and StorageClass. Confirm that the destination Supervisor namespace has an appropriate storage policy and that `CnsRegisterVolume` is available.

### 2. Protect the source volume

Create a CSI `VolumeSnapshot` where supported. The snapshot is a rollback safeguard; it is not used to move the data.

### 3. Back up application metadata

Use Velero to capture namespaced application resources without snapshotting volume data. Restore those resources into the destination namespace while excluding PVCs, because the destination PVC will be created separately around the adopted FCD.

### 4. Quiesce and detach

Stop all writers, set the source PV reclaim policy to `Retain`, delete the source PVC and wait until the source `VolumeAttachment` has disappeared. Do not register an FCD that remains attached to a source node.

### 5. Register the FCD with the Supervisor

Create a `CnsRegisterVolume` resource in the destination Supervisor namespace. When registration succeeds, the Supervisor creates a new PVC/PV pair whose backing volume is the original FCD.

### 6. Expose the volume to VKS

Create a static VKS PV whose CSI `volumeHandle` is the **Supervisor PVC name**, not the FCD UUID. Bind a static VKS PVC to this PV.

### 7. Validate and complete cutover

Confirm that the VKS PVC is bound, mount it in a validation pod, verify known data, then start the migrated workload. Retain source rollback objects until application validation is complete.

## Key safety rules

- **Snapshot before destructive changes**, where a compatible snapshot class is available.
- **Set the source PV to `Retain` before deleting the source PVC.**
- **Stop every writer before detaching the FCD.** Scaling Deployments alone may not stop StatefulSets, Jobs, standalone Pods or operators.
- **Wait for source `VolumeAttachment` removal.** Do not assume deletion of the PVC immediately detaches the disk.
- **Do not use the FCD UUID as the VKS PV `volumeHandle`.** The VKS PV must reference the Supervisor PVC created by `CnsRegisterVolume`.
- **Do not remove source PV finalizers as routine cleanup.** Delete the retained source PV only after destination validation; forcibly removing finalizers should be an exceptional recovery action.
- **Keep rollback assets until sign-off.** This includes the source snapshot, retained source PV metadata and the recorded FCD UUID.

## Example `CnsRegisterVolume`

```yaml
apiVersion: cns.vmware.com/v1alpha1
kind: CnsRegisterVolume
metadata:
  name: register-application-data
  namespace: destination-supervisor-namespace
spec:
  volumeID: "2c5999e4-e4a7-4cf8-9220-ac9f2d04f4b1"
  accessMode: ReadWriteOnce
  pvcName: data-volume-adopted
```

Wait for registration and inspect any reported error:

```bash
kubectl --kubeconfig="${SUPERVISOR_KUBECONFIG}" \
  -n destination-supervisor-namespace wait \
  --for=jsonpath='{.status.registered}'=true \
  cnsregistervolume/register-application-data \
  --timeout=5m

kubectl --kubeconfig="${SUPERVISOR_KUBECONFIG}" \
  -n destination-supervisor-namespace get \
  cnsregistervolume/register-application-data \
  -o jsonpath='{.status.error}{"\n"}'
```

## Validation checklist

- Source application is stopped and no writers remain.
- Source PV reclaim policy is `Retain`.
- Source `VolumeAttachment` no longer exists.
- `CnsRegisterVolume.status.registered` is `true`.
- The created Supervisor PVC is `Bound`.
- The Supervisor PV `volumeHandle` matches the captured FCD UUID.
- The VKS PV points to the Supervisor PVC name.
- The VKS PVC is `Bound`.
- A validation pod can mount and read the expected data.
- The restored workload starts successfully and passes application checks.

## Limitations and assumptions

| Item | Notes |
|---|---|
| Status | Example validated-solution workflow; test against the exact VCF, Supervisor, CSI and source-platform versions in use. |
| Data movement | No filesystem copy occurs. The existing FCD is re-registered. |
| Downtime | Required while the source is quiesced, detached and adopted by VKS. |
| Source storage | Must be a vSphere CSI block volume represented by an FCD. |
| Access mode | Examples use `ReadWriteOnce`; adapt only where the source and destination support the required mode. |
| Destination API | The Supervisor must provide `CnsRegisterVolume`. |
| Storage policy | The destination Supervisor namespace must permit a policy compatible with the FCD. |
| Cross-vCenter use | Requires the FCD to be migrated to the destination vCenter before registration. |
| Application translation | Images, ingress classes, security settings, StorageClasses and operators may require destination-specific changes. |

## Related documentation

This repository accompanies the [whitepaper](https://www.vmware.com/docs/vmw-kubernetes-workload-migration-to-vks) on migrating Kubernetes workloads to VKS. Validate the procedure against current product documentation and support guidance before production use.

For a visual demo, see [Turtle Demo](https://github.com/darkmesh-b/turtle-pv-demo).
