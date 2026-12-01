# FCD adoption companion script

[`zero-copy-migration-poc-script.sh`](zero-copy-migration-poc-script.sh) performs the storage cutover from the [OpenShift-to-VKS walkthrough](../examples/1-OCP-VKS-migration-example.md). It uses `kubectl` for all three APIs; the `OCP_*` variable names remain compatible with the walkthrough. A VKS source must use the separate [VKS-to-VKS method](../../VKS-to-VKS/README.md).

## Run

Use Bash, `kubectl` and `jq`. Complete kubeconfig setup, backups, source quiescing and destination datastore/policy checks first. Both destination namespaces must already exist. This script supports **ReadWriteOnce filesystem volumes**; it does not back up data, stop controllers, restore manifests or restart applications.

From `vSphere-CSI-K8s-to-VKS`, set the variables from the walkthrough:

```bash
export OCP_KUBECONFIG="$HOME/ocp-kubeconfig"
export VKS_KUBECONFIG="$HOME/vks-kubeconfig"
export SUPERVISOR_KUBECONFIG="$HOME/supervisor-kubeconfig"
export SOURCE_NS=default
export TARGET_NS=migration-target
export SUPERVISOR_NS=migration-target  # hosting Supervisor namespace; verify separately
export PVC_NAME=data-migration-test

bash scripts/zero-copy-migration-poc-script.sh --help
bash scripts/zero-copy-migration-poc-script.sh
```

Set `FSTYPE` to the verified filesystem if the source PV omits `spec.csi.fsType`. Optional `OCP_CONTEXT`, `VKS_CONTEXT` and `SUPERVISOR_CONTEXT` select explicit contexts; otherwise each kubeconfig's current context is pinned at startup. Access must include reading the `kube-system` namespace on all three APIs for distinct-cluster checks, plus the storage operations in the walkthrough.

Run the script in a separate process; sourcing it is intentionally a no-op. After preflight and server dry-runs, enter the **exact displayed FCD UUID** to authorize cutover. The old `CONFIRM_DESTRUCTIVE_CUTOVER=YES` setting no longer approves deletion.

The operator console supplies the selected workload's discovered FCD UUID on stdin. It pins the reviewed objects using `EXPECTED_SOURCE_PVC_UID`, `EXPECTED_SOURCE_PV_UID`, `EXPECTED_SOURCE_CLUSTER_UID`, `EXPECTED_VKS_CLUSTER_UID` and `EXPECTED_SUPERVISOR_CLUSTER_UID`. Direct script users can also set these optional variables. [Automated walkthrough](../examples/2-migration-console.md)

## Safeguards and recovery

- Rejects mismatched source PVC/PV identities, non-FCD handles, active source pods and existing destination objects.
- Sets the source PV to `Retain` with UID/resourceVersion checks, then deletes only the observed source PVC using API deletion preconditions.
- Waits for PVC deletion, attachment removal and source PV release before registration. Polling and API requests have time limits.
- Creates destination objects without overwriting them; checks registration errors and verifies the Supervisor/VKS disk, claim UIDs, capacity and filesystem.
- Saves source definitions, destination manifests and created-object identities in a private evidence directory. Set `OUTPUT_DIR` to a **new** directory to choose its location; otherwise the printed temporary directory is retained. These records are not a data backup.

If a step fails, inspect that directory and the current storage state before retrying. A partial run deliberately stops on existing targets. There is no automatic rollback, source-PV deletion, snapshot cleanup or finalizer removal. After success, review the verified storage chain, complete any selected read-only content checks and retain rollback assets until application sign-off. The console can skip content checks, take a bounded deterministic sample, or hash a named file. [Console verification options](../examples/2-migration-console.md#3-approve-the-cutover)

## Checks

```bash
python3 scripts/tests/test_zero_copy_script.py
python3 scripts/tests/test_migration_console.py
```

These suites use simulated Kubernetes APIs. The lab records cover the original storage script, the console workflow and the optional content check. [Storage validation](tests/live-validation-2026-11-12.md) · [Console validation](tests/live-console-validation-2026-11-23.md) · [Discovery and sample validation](tests/live-console-discovery-2026-12-01.md)
