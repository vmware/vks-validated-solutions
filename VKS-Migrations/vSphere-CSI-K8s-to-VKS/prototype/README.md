# FCD handoff prototype

The **VKS Migrations** vSphere Client plug-in runs as a Supervisor Service. It pairs the signed-in operator with a Supervisor namespace and VKS cluster, discovers workloads on enrolled source clusters, and runs the storage cutover and Velero restore. [Service installation and vCenter registration](client_plugin/INSTALL.md) · [vSphere Client walkthrough](../examples/4-vsphere-client-plugin.md)

The workstation operator console provides the same migration worker. It discovers vSphere CSI source volumes, lets you select the source and VKS destination, then quiesces the selected Deployment, takes a rollback snapshot when available, backs up the Deployment with Velero and runs the adoption script. The handoff verifies the backing disk before restore. An optional deterministic sample or named-file SHA-256 checks content. A separate sign-off starts the destination Deployment. [Console walkthrough](../examples/2-migration-console.md) · [Live console validation](../scripts/tests/live-console-validation-2026-11-23.md)

This prototype connects the [guarded FCD adoption workflow](../scripts/README.md) to a Velero restore of one Deployment. A Supervisor controller checks the adopted disk and writes a proposed Velero `Restore` to the status of a namespaced `FCDHandoff`. A destination-only Velero plugin checks the VKS binding again when Velero processes the Deployment and returns it with zero replicas.

| Component | Inputs and effects |
|---|---|
| Existing cutover script | Performs the approved storage operation and records the source and destination identities. Keep its private evidence and rollback assets. |
| Controller | Polls handoffs in one Supervisor hosting namespace every 15 seconds. Reads the Supervisor and VKS storage chains and updates only handoff status. `Prepared` means the checked identities matched. `Blocked` includes the reason and removes the draft. |
| Restore plugin | Handles marked Deployment restores in VKS. Checks cluster, PVC and PV UIDs, claim reference, CSI driver and handle, filesystem, capacity and reclaim policy. Rejects a missing or replaced claim and records the run UID on the restored Deployment. Ordinary restores pass through. |
| Operator | Verifies application data through a read-only mount, reviews the draft and submits it on the destination VKS cluster. Checks the restored application configuration before enabling writers. |

The first version covers one same-vCenter `ReadWriteOnce` filesystem volume with the same application claim name on both clusters. In the VKS lab, Velero v1.18.2 restored a marked Deployment, rejected a saved restore after the PVC was replaced, and passed an ordinary restore through. The controller also verified an existing retained disk across the real Supervisor and VKS APIs using read-only access. The restore tests used unmounted storage fixtures. Supervisor Service installation and a full source-disk cutover remain untested. [Live validation record](../scripts/tests/live-handoff-validation-2026-11-23.md)

## Build and test locally

Run from this directory with Go 1.25.8 or later. The plugin targets the Velero v1.18.2 SDK.

```bash
CGO_ENABLED=0 go test -v ./...
CGO_ENABLED=0 go build ./cmd/...
```

The regression tests exercise the controller-to-plugin handoff, repeat reconciliation, a wrong FCD, a stale draft after same-name PVC replacement, and restores unrelated to migration.

## Prepare the lab

Use the [kubeconfig guide](../examples/0-obtain-kubeconfigs.md) and the [storage walkthrough](../examples/1-OCP-VKS-migration-example.md). Choose a disposable Deployment that directly references one application PVC. For a manual handoff, on the **Deployment metadata** in the backup, `app.kubernetes.io/name` must equal its name and uniquely select it in the source namespace. The operator console supplies its own unique backup label. Capture the manual manifest backup with the Deployment scaled to zero. Complete the guarded adoption and any chosen read-only content check before submitting a restore. For this prototype, defer the walkthrough's application restore until the draft is prepared. Keep GitOps, autoscalers and other writers paused.

Use the Supervisor hosting namespace and the VKS application namespace as separate inputs. Trust the operators who can create handoffs and submit Velero restores. Restore annotations carry the reviewed identity and are editable by anyone authorized to create a Restore. The plugin performs an item-time check, and scaling the workload later still requires the operator's data and binding checks.

### Run the controller

For a lab run from a workstation, install the CRD once on the Supervisor. Set the kubeconfig paths, context names and namespaces to the values verified for the adoption.

```bash
kubectl --kubeconfig="$SUPERVISOR_KUBECONFIG" --context="$SUPERVISOR_CONTEXT" \
  create -f config/fcdhandoffs.yaml

CGO_ENABLED=0 go run ./cmd/controller \
  --supervisor-kubeconfig="$SUPERVISOR_KUBECONFIG" --supervisor-context="$SUPERVISOR_CONTEXT" \
  --supervisor-namespace="$SUPERVISOR_NS" --vks-namespace="$TARGET_NS" \
  --vks-kubeconfig="$VKS_KUBECONFIG" --vks-context="$VKS_CONTEXT"
```

The Supervisor identity needs `list` on handoffs, `update` on their status, and `get` on the relevant PVCs, PVs and the `kube-system` namespace. The destination identity needs `get` on the relevant VKS PVCs, PVs and `kube-system`. Keep kubeconfigs outside the repository. For the in-cluster deployment and Carvel package source, see [Supervisor Service packaging](service/README.md).

### Install the destination plugin in the lab

Build the Dockerfile's `restore-plugin` target for the platform of the Velero server, and publish it to a registry that VKS can access. Set `PLUGIN_IMAGE` to that image reference. During an idle Velero maintenance window, install it and confirm the server lists `migration.vks.example/check-deployment` as a RestoreItemAction.

```bash
velero --kubeconfig="$VKS_KUBECONFIG" --kubecontext="$VKS_CONTEXT" \
  plugin add "$PLUGIN_IMAGE" --confirm
velero --kubeconfig="$VKS_KUBECONFIG" --kubecontext="$VKS_CONTEXT" plugin get
```

The plugin uses the destination Velero service account to read the VKS binding. The example assumes Velero runs in the `velero` namespace. If it runs elsewhere, set the controller's `--velero-namespace` and Velero CLI namespace accordingly.

### Prepare the handoff and review the draft

Set `EVIDENCE` to the private evidence directory from the successful script run. Use the source manifest backup name as `BACKUP_NAME`, the selected Deployment name as `DEPLOYMENT`, and a fresh handoff name as `HANDOFF`. The following commands generate the request from the recorded storage identities. Review it and confirm both cluster UIDs against the intended endpoints before creating it.

```bash
umask 077
WORK=$(mktemp -d)
SUP_UID=$(kubectl --kubeconfig="$SUPERVISOR_KUBECONFIG" --context="$SUPERVISOR_CONTEXT" \
  --request-timeout=10s get ns kube-system -o jsonpath='{.metadata.uid}')
VKS_UID=$(kubectl --kubeconfig="$VKS_KUBECONFIG" --context="$VKS_CONTEXT" \
  --request-timeout=10s get ns kube-system -o jsonpath='{.metadata.uid}')

jq -es --arg supervisorUID "$SUP_UID" --arg vksUID "$VKS_UID" \
  --arg name "$HANDOFF" --arg deployment "$DEPLOYMENT" --arg backup "$BACKUP_NAME" \
  -f config/from-evidence.jq "$EVIDENCE/source-pvc.json" "$EVIDENCE/source-pv.json" \
  "$EVIDENCE/supervisor-pvc.json" "$EVIDENCE/supervisor-pv.json" \
  "$EVIDENCE/destination-pvc-bound.json" "$EVIDENCE/destination-pv-bound.json" > "$WORK/handoff.json"
cat "$WORK/handoff.json"
```

```bash
kubectl --kubeconfig="$SUPERVISOR_KUBECONFIG" --context="$SUPERVISOR_CONTEXT" \
  -n "$SUPERVISOR_NS" create -f "$WORK/handoff.json"
kubectl --kubeconfig="$SUPERVISOR_KUBECONFIG" --context="$SUPERVISOR_CONTEXT" \
  -n "$SUPERVISOR_NS" wait --for=jsonpath='{.status.phase}'=Prepared \
  "fcdhandoff/$HANDOFF" --timeout=60s
kubectl --kubeconfig="$SUPERVISOR_KUBECONFIG" --context="$SUPERVISOR_CONTEXT" \
  -n "$SUPERVISOR_NS" get fcdhandoff "$HANDOFF" -o json > "$WORK/observed.json"
jq -e 'select(.status.phase == "Prepared" and .status.observedGeneration == .metadata.generation) |
  .status.restore // empty' "$WORK/observed.json" > "$WORK/restore.json"
```

Inspect `.status.message` on a blocked request. The spec is immutable so a corrected request has a new run UID. Review the restore's backup, label selector and namespace mapping. The restore includes only Deployments. Prepare dependent ConfigMaps, Secrets and other application dependencies separately. Confirm the target Deployment is absent and the named backup is available on VKS.

After operator review and successful data validation, create the draft once on VKS. Verify that Velero reports `Completed` and that the intended Deployment exists at zero replicas with the handoff's UID in `migration.vks.example/run-uid`. A selector matching no Deployment can yield an empty restore. In the stale-PVC lab test Velero counted one processed item even though the restore was `PartiallyFailed` and no Deployment existed. Keep the Deployment stopped on any mismatch.

```bash
kubectl --kubeconfig="$VKS_KUBECONFIG" --context="$VKS_CONTEXT" create -f "$WORK/restore.json"
```


