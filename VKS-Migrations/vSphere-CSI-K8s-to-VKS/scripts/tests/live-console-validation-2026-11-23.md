# Operator console lab validation, 23 November 2026

The workstation console discovered a running Deployment on a new vanilla Kubernetes cluster, matched its PVC and PV to the physical FCD, and stopped the approved migration in **Preflight**. The destination Supervisor quota webhook could not validate the certificate of its storage service. The source kept its running replica, bound PVC and original data. A separate blank-disk registration reproduced the same error inside the actual CNS controller.

## Environment

| Component | Tested configuration |
|---|---|
| vSphere | vCenter 9.0.2 build 25148086, vSAN, one vCenter for source and destination, govc 0.56.0 |
| Vanilla source | Single Ubuntu 22.04 VM, 4 vCPUs, 8 GiB RAM, hardware version 19, kubeadm v1.35.10, Flannel, vSphere CSI v3.7.4. The node provider ID matched the VM BIOS UUID. |
| Application | One running Deployment with an application-specific Pod selector and no pre-existing migration label. One static 1 GiB ext4 ReadWriteOnce FCD, one bound PVC and a known marker file. |
| Supervisor and destination | Namespace-scoped Supervisor access on v1.32.9+vmware.2-fips. Destination VKS v1.35.5+vmware.1. Separate Supervisor hosting and VKS application namespaces. |
| Velero | Two isolated v1.18.2 servers, AWS plugin v1.14.0, a shared S3-compatible bucket and prefix over verified HTTPS, and the prototype restore plugin on VKS. Both lab backup locations reported `Available`. |
| Console | Workstation mode with three pinned contexts and the Go handoff verifier. The optional eight-resource service payload passed server-side dry-run on the vanilla API. Supervisor Service installation requires a platform installation context. |

## Live observations

| Check | Result |
|---|---|
| Discovery and approval | The console selected the expected Deployment, live replica count, claim UID, PV UID, capacity, filesystem and direct FCD UUID. The run submitted through the console API stopped at the Supervisor PVC admission check before the worker scaled the source or invoked the cutover script. |
| Admission and physical registration | A server-side dry-run of the prebound Supervisor PVC and the CNS controller handling a separately created blank FCD both hit `validate-quota-on-create.k8s.io`. The error contained `x509: certificate signed by unknown authority`. The diagnostic registration produced no bound claim. |
| Source integrity after the rejected run | Live reads matched the original Deployment generation and UID, replica count, PVC and PV UIDs, claim binding and file SHA-256. The destination application namespace contained neither a restored Deployment nor an adopted claim. |
| Source protection, tested separately | With the disposable writer quiesced, CSI detached the disk. The console's snapshot operation produced a bound, ready 1 GiB snapshot through a class with `Retain`. Its non-root reader mounted the source read-only, matched the independent marker checksum and removed its own completed Pod. The original writer returned to one available replica and read the same bytes after reattachment. |
| Backup exchange and plugin | The console's backup operation backed up a separate zero-replica Deployment selected by a unique run label. The source reported exactly one item. The VKS server discovered the same backup in the shared store and reported `Completed`. A live Velero server status request listed the prototype restore action. |
| Access and cleanup | After the attachment tests, the dedicated CSI user's temporary `Datastore.FileManagement` grant was revoked. A fresh vCenter read matched its original non-propagating read-only datastore binding and the temporary role was removed. The first unused VM clone, its boot seed, the blank probe disk and its registration, the failed store Pod and the metadata probe Deployment were verified absent. |
| Existing inventory | All 45 original VKS Deployments and StatefulSets, 7 VKS PVs, 21 VKS namespaces and 11 hosting-namespace Supervisor PVCs retained their original UIDs. |

The workstation console also displayed the Supervisor admission error directly on a fresh discovery scan. The service image was not built on the workstation because its Docker daemon was unavailable. The controller, verifier and restore plugin were built and exercised separately. The source CSI release included the tagged vanilla driver manifest. [Upstream vSphere CSI v3.7.4](https://github.com/kubernetes-sigs/vsphere-csi-driver/tree/v3.7.4/manifests/vanilla)

The requested source VM, running test application, FCD, rollback snapshot, backup evidence, isolated Velero servers and empty destination application namespace remain available for inspection. The operator configuration, source kubeconfig and resource inventory are private workstation files. A future attachment requires the datastore permission to be available to the CSI driver again. The Supervisor admission error still needs a platform repair before an actual migration can complete.

## Offline and browser checks

The migration console suite passed nine tests using the real Bash cutover and simulated Kubernetes APIs. These cover a successful restore held at zero until sign-off, checksum failure, stale discovery, missing protection acknowledgement, a competing consumer, filesystem and snapshot selection, an interrupted worker, and a source restart before sign-off. Replacing the FCD after discovery invalidated the selection. After a new scan, the worker used the discovered identifiers even when an older client supplied different ones. The original Bash suite passed all 21 tests. Four Go tests passed for controller reconciliation, binding replacement and restore selection, including the run-specific label.

Headless Chrome exercised the blue console theme on desktop and mobile, including discovery, workload approval, run history, separate sign-off and completion against the simulated APIs. The approval request contained the selected workload and its discovery signature. Both storage identifiers were available in a read-only disclosure. A foreign-origin mutation received HTTP 403. After reloading the live workstation console, Chrome verified the updated form, the Supervisor admission warning and the saved preflight run.

Physical FCD adoption into VKS, the destination checksum on that disk, and destination writer startup remain unverified in this lab. The earlier isolated VKS test exercised real Velero restore processing and rejection of a replaced PVC. [Earlier controller and plugin validation](live-handoff-validation-2026-11-23.md)
