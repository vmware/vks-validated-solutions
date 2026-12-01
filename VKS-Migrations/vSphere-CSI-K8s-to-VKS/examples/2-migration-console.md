# Migrate one Deployment with the operator console

The console scans one non-VKS source namespace, adopts its existing vSphere CSI disk using the companion script, and restores the Deployment through Velero on VKS. It serves a private browser UI on the operator workstation. The same worker can run in the optional Supervisor Service deployment. [Kubeconfig setup](0-obtain-kubeconfigs.md) · [Storage walkthrough](1-OCP-VKS-migration-example.md) · [Supervisor Service setup](../prototype/service/README.md)

## 1. Connect the clusters

Supply kubeconfigs for the non-VKS source clusters, destination VKS clusters and their hosting Supervisors. The application and hosting namespaces must already exist. Install Velero on each source and destination with access to the same backup bucket and prefix, enable backup sync on VKS, and install the matching prototype restore plugin on VKS. For Supervisor mode, also install the matching controller and handoff CRD. [Destination plugin installation](../prototype/README.md#install-the-destination-plugin-in-the-lab)

For the workstation, use Python 3.10 or later, Go as specified in the prototype module, Bash, kubectl and jq. From the repository's `VKS-Migrations` directory:

```bash
cd vSphere-CSI-K8s-to-VKS/prototype
umask 077
WORK=$(mktemp -d)
go build -o "$WORK/fcd-handoff" ./cmd/controller
jq --arg binary "$WORK/fcd-handoff" '.controllerBinary = $binary' \
  console/example.json > "$WORK/console.json"
```

Edit the private copy of `console.json`. The [example configuration](../prototype/console/example.json) accepts named entries under `sources` and `destinations`. The previous single-route configuration also works.

- Give each source entry a trusted kubeconfig containing the vanilla contexts you want to probe. Omit `context` to discover contexts in that file on each refresh, or set it to pin one context. Each discovered context is pinned explicitly for Kubernetes operations. [kubectl context listing](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_config/kubectl_config_get-contexts/)
- Give each destination entry its VKS context, its hosting Supervisor context and namespace, and the assigned Supervisor storage class. Add an entry for each VKS destination you want in the selector. Each application cluster has its own Velero namespace and backup location name.
- In local mode, a configured application `namespace` is an optional initial selection and a fallback for credentials with restricted listing. In `supervisor` mode, set the VKS namespace to the one watched by the installed handoff controller. The local mode runs the Go verifier directly, and Supervisor mode submits the handoff to that controller.
- The optional named-file check uses `readerImage` with `sh`, `readlink` and `sha256sum`. The optional sample uses `sampleReaderImage` with Python 3 on Linux. For either check, make the chosen image available on both clusters.

```bash
python3 -m console.server --config "$WORK/console.json" --state-dir "$WORK/runs"
```

Open `http://127.0.0.1:8765`. Use a durable private directory for real migrations. The state directory holds the run journal, source manifest, checksums, Velero objects, and the script's storage evidence. Reuse this directory after restarting the console.

## 2. Scan and review

Choose a **Source cluster** and **Source namespace**. The console probes the vSphere `CSIDriver` registration and groups bound `ReadWriteOnce` filesystem PVs with a direct FCD UUID by their claim's namespace. The count is the number of candidate disks. Choose a **Destination VKS cluster** and an active **Destination namespace**. The hosting Supervisor follows the VKS selection. **Refresh connections** repeats the probes. CNS records cluster IDs and Kubernetes entity metadata for volumes. The console uses Kubernetes access to resolve those volumes to their current workload owners. [Kubernetes CSI driver](https://kubernetes.io/docs/reference/kubernetes-api/storage/csi-driver-v1/) · [CNS cluster metadata](https://developer.broadcom.com/xapis/vsan-management-api/latest/vim.cns.ContainerCluster.html)

Select **Scan source** to check the chosen route. Discovery reads cluster and namespace identities, Deployments and claim consumers, PVC/PV bindings, snapshot classes and destination names. It reports blockers per workload, checks both backup locations, and previews Supervisor admission for the first candidate with server-side dry runs. Each approved volume gets its own preflight. A Deployment must reference exactly one bound claim. A competing writer, an HPA or a destination name collision blocks selection. When the PV omits `fsType`, confirm the filesystem already on the disk and enter it in the plan. Changing a selector clears the reviewed plan. If the Supervisor credential expires, you can still inspect source workloads. Renew access and scan again to enable approval.

## 3. Approve the cutover

Pause external writers and reconcilers, retain an independent data backup, and check destination datastore access and policy. Choose a compatible source snapshot class when one is available.

The handoff always compares the source PV's FCD UUID with the backing disk reached through the VKS PV, Supervisor PVC and Supervisor PV. Within the same vCenter this establishes disk identity with a fixed number of API reads. **Content verification** adds an optional comparison while application writers are stopped.

| Choice | What the worker compares |
|---|---|
| **Skip content check** (default) | Performs the storage binding checks and proceeds without mounting the PVC in a reader. |
| **Deterministic file sample** | Independently selects up to eight readable, non-empty regular files on each side in depth-first, byte-sorted path order. SHA-256 covers each relative path, size, offsets and sampled bytes. Files up to 12 KiB are read in full. Larger files contribute 4 KiB each from the beginning, middle and end. The maximum is 96 KiB per side. |
| **SHA-256 of a named file** | Reads the complete regular file at the supplied path relative to the PVC root. An optional independent SHA-256 is checked on the source before adoption. |

The sample skips symlinks, special files, inaccessible files and other mounted filesystems. It descends up to 32 directories deep and examines up to 4,096 entries. Exceeding the entry budget before obtaining the sample, finding no readable data, or getting different reports stops the run. Matching samples cover the selected bytes. Detecting arbitrary changes elsewhere requires reading the remaining data or comparing trusted digests for the exact disk states.

Review the selected Deployment and claim, confirm the preparation checkbox, and select **Approve and migrate**. The console uses the storage identifiers captured during discovery. You can inspect them under **Storage identifiers**. The worker checks the selection against the live binding before any source write. The run proceeds through five stages.

1. Tests Supervisor admission, checks both Velero storage locations and queries the running destination server for the restore plugin.
2. Scales the reviewed source Deployment to zero, waits for all consumers to leave the claim, takes the selected rollback snapshot and runs the chosen content check, if any, through a read-only Pod.
3. Creates a manifest-only Velero backup of the stopped Deployment and waits for the same backup to appear on VKS.
4. Invokes the existing Bash cutover directly. The script confirms the approved FCD, retains the source PV, deletes the approved PVC with UID and resource-version preconditions, waits for release and detachment, registers the FCD, then binds and verifies the destination PV/PVC.
5. Builds a handoff from the script's evidence, verifies both storage chains, repeats any selected content check through a read-only destination Pod, and submits the scoped Velero restore. The restored Deployment must be at zero replicas with the handoff UID.

Successful readers are removed using their own UID and resource version. The run journal records the route and any computed digests. Sample reports also include the algorithm version, file count and bytes read.

## 4. Sign off and start the workload

In **Migration runs**, review the backing disk and any content-check results, then check the destination application configuration. This version restores the Deployment. Prepare its required Secrets, ConfigMaps, ServiceAccounts, Services and other application dependencies separately. Select **Start destination workload** after sign-off. The worker uses the run's saved route, rechecks the source's retained, detached state and the destination binding and Deployment identity, restores the original replica count and waits for availability. A source already at zero can be signed off at zero.

A failed or interrupted operation stays visible with its last stage. Inspect its private evidence and live resource identities before recovery. The worker never automatically reruns an interrupted cutover or restarts source writers. A failed preflight can be submitted again after the problem is resolved. Keep rollback assets and failed readers until validation and sign-off. [Storage safeguards and recovery](../scripts/README.md#safeguards-and-recovery)

The lab records cover discovery and the bounded reader on both clusters, plus the earlier Velero backup sync and Supervisor admission checks. [Discovery and sample validation](../scripts/tests/live-console-discovery-2026-12-01.md) · [Earlier console validation](../scripts/tests/live-console-validation-2026-11-23.md)
