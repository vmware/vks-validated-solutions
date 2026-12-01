# Velero FCD handoff validation on 23 November 2026

The destination plugin worked with the stock Velero v1.18.2 server on VKS. A matching handoff restored one stopped Deployment. Replaying the same handoff after replacing its destination PVC produced an item error and left the Deployment absent. The storage checks also ran against a real retained FCD with read-only access. The live restore and the physical-disk check used separate volumes. [Prototype guide](../../prototype/README.md)

## Lab setup

| Where | What ran |
|---|---|
| Supervisor | Kubernetes `v1.32.9+vmware.2-fips`. The hosting-namespace identity could read the PVC/PV chain and request a PVC. It lacked cluster-wide CRD creation privileges. |
| VKS | Kubernetes `v1.35.5+vmware.1` on four amd64 nodes. Three fresh namespaces held the source manifest, destination and test Velero server. The source and destination of the **manifest restore** were on this VKS cluster. |
| Velero | A second v1.18.2 server used the AWS plugin v1.14.0 and an isolated S3-compatible store. The existing installation's default backup storage location reported `Unavailable`. The test server loaded the SHA-256-verified Linux plugin binary from its plugin directory. |
| Workstation | `kubectl` v1.35.0 and the compiled controller. A loopback Kubernetes v1.32.0 API server hosted the shipped handoff CRD, rendered Supervisor RBAC and fixture storage objects. The rendered controller Deployment passed server-side dry-run there. |

## Observations

| Check | Result |
|---|---|
| Existing storage chains, read-only | The Supervisor verifier accepted all six bound vSphere CSI chains inspected. One VKS PV satisfied the destination checks, including `Retain`. The other five had reclaim policy `Delete`. |
| Controller with both real storage APIs | The production reconcile function read the retained chain and recorded `Prepared` on the local API. Changing the expected FCD UUID in a second request produced `Blocked` with a Supervisor handle mismatch. The draft for the existing chain stayed on the workstation. |
| Handoff request and controller loop | The evidence-to-request filter consumed synthetic source records and the fixture bindings. The local API enforced the immutable spec. Using the rendered service-account permissions on that API, the controller wrote a scoped restore draft and kept its resource version stable across another polling interval. |
| Matching VKS claim | The real VKS binder bound a static test PV and PVC. Velero backed up one scaled-to-zero Deployment and restored it into the mapped namespace. The restore reported `Completed`, one of one item. The destination Deployment carried the reviewed run UID, referenced the expected PVC and had zero replicas. |
| Same-name PVC replacement | After removing the test Deployment, the test bound a new PVC of the same name to a different test PV. Replaying the saved draft produced `PartiallyFailed` with one claim-identity error. Velero's progress counter still showed one of one item. Independent API reads found no destination Deployment, application Pod or matching VolumeAttachment. The controller removed the draft and recorded `Blocked`. |
| Ordinary Velero restore | An unmarked restore from the same backup completed with an identical Deployment spec and no handoff annotation. |

The restore tests used static PVs with unique synthetic Supervisor PVC handles and node affinity matching zero VKS nodes. The fixture Supervisor PVC/PV pair lived on the local API. All live application manifests stayed at zero replicas. The original backup was taken at zero, and the Go regression test separately exercises the plugin changing a two-replica input to zero.

Two setup issues affected early test runs. The isolated Velero installation needed its expected `velero` Deployment metadata and permissions for built-in actions, informer reads and patching the restored Deployment's managed fields. These changes were confined to the temporary installation. A subsequent backup and marked restore both completed.

## Physical cutover and service installation

A new 1 GiB Supervisor PVC was rejected by the `validate-quota-on-create.k8s.io` webhook. Its call to the CNS requested-capacity service failed TLS certificate verification with `x509: certificate signed by unknown authority`. A separate dynamically provisioned VKS claim stayed `Pending` and reported the same error when CSI tried to create its Supervisor PVC.

A full cutover still requires a disposable non-VKS vSphere CSI source, working Supervisor storage admission and a read-only checksum comparison after adoption. The existing storage script rejected a deliberately repeated source and destination cluster during live preflight. FCD registration, application mounts and writer restart remain untested in this run. Installing the controller as a Supervisor Service also requires a published controller image and Carvel bundle plus an identity authorized to register and install the service. The standalone CRD supports the workstation-controller path. [Storage walkthrough](../../examples/1-OCP-VKS-migration-example.md) · [Handoff CRD](../../prototype/config/fcdhandoffs.yaml) · [Supervisor Service package](../../prototype/service/README.md)

## Cleanup and repeatability

All three test namespaces, both static PVs and the temporary cluster role and binding were verified absent. The Supervisor had no PVC under any of the four names used or requested by the test. The local API and controller were stopped and their temporary credentials and test S3 password were removed. Final API reads matched the starting UIDs for all **45 VKS Deployments and StatefulSets, 7 VKS PVs, 11 hosting-namespace Supervisor PVCs and 21 VKS namespaces**.

For a repeat run, delete test Restores while their Velero server is still running. During this teardown the namespace controller removed the server before five Restore finalizers had completed. The stock v1.18.2 restore reconciler was run from the workstation for those five recorded UIDs. It processed their normal deletion after the private store and backup were gone, and the namespace finished terminating.

All three prototype Go tests and all 20 storage-script regression tests passed without skips. Both binaries built for Linux amd64, `go vet` and `bash -n` passed, and ytt rendered the seven payload resources and two service-definition documents. [Go tests](../../prototype/internal/handoff/handoff_test.go) · [Storage-script suite](test_zero_copy_script.py)
