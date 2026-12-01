# Migrate one Deployment from the vSphere Client

Open **VKS Migrations** in the vSphere Client to move a Deployment and its existing vSphere CSI disk from a non-VKS cluster to VKS on the same vCenter. The Supervisor Service runs the guarded adoption script and restores the Deployment with Velero. You can also use destination discovery and admission checks independently of a workload migration. [Lab results and tested scope](../scripts/tests/live-client-plugin-2026-12-01.md)

## 1. Enroll the source and destination

The platform administrator installs the service and registers its HTTPS manifest with vCenter. Each destination route identifies a Supervisor hosting namespace and a VKS cluster. The operator chooses the application namespace inside that cluster during discovery. [Install the Supervisor Service and register the plug-in](../prototype/client_plugin/INSTALL.md)

To enable **Workload migration**, set the package value `pluginSourcesSecret` to a Secret with the approved non-VKS source kubeconfigs. Its keys appear as files under `/sources` in the service Pod. For example, a Secret key `vanilla-lab.yaml` and a context named `vanilla-lab` can be enrolled by adding this top-level field to the private enrollment JSON.

```json
{
  "migration": {
    "sources": {
      "vanilla-lab": {
        "kubeconfig": "/sources/vanilla-lab.yaml",
        "context": "vanilla-lab",
        "velero": "velero",
        "location": "default"
      }
    }
  }
}
```

Set `storageClass` on the intended destination route to the storage class assigned to its Supervisor namespace. For a route using a non-default Velero installation, also set `veleroNamespace` and `backupLocation`. Omitting `context` from a source profile lets the selector discover contexts in that kubeconfig. The service uses the enrolled source credential to read the source, quiesce the selected Deployment and perform the approved PVC handoff. Enroll only sources that the service's migration operators may use.

Install Velero on source and destination with access to the same backup bucket and prefix and enable backup sync on VKS. Install the matching restore plugin into destination Velero. Prepare a source Deployment using one bound `ReadWriteOnce` filesystem PVC with a direct vSphere CSI FCD handle, and an existing destination application namespace. For a manually created source FCD, verify that the source CSI driver has registered it in CNS before relying on snapshot protection. The service runs the handoff verifier in its own Pod. [Destination Velero plugin setup](../prototype/README.md#install-the-destination-plugin-in-the-lab) · [Storage prerequisites](1-OCP-VKS-migration-example.md)

## 2. Connect your operator session

1. Sign in to the vSphere Client and open **VKS Migrations**. Verify the displayed user, choose **Destination route**, and check the Supervisor namespace and VKS cluster.
2. Select **Connect Kubernetes access**. On your workstation, change to `vSphere-CSI-K8s-to-VKS/prototype` and set `PLUGIN_URL` to the service's HTTPS origin supplied by the administrator. Run the command shown in the plug-in. If the workstation uses private trust anchors, append `--plugin-ca /path/to/plugin-ca.pem` and `--supervisor-ca /path/to/supervisor-ca.pem` as applicable.
3. Enter the one-time pairing code and the selected user's SSO password at the terminal prompts. The helper obtains separate Supervisor and guest API credentials from WCP. The service verifies the vSphere Client identity against both Kubernetes APIs and checks Supervisor group membership. The default operator group is `Administrators` in the enrolled SSO domain. Each API still evaluates the operator's permissions for the requested resource.
4. Return to the tab when **Kubernetes access connected** appears. Select **Disconnect** when finished. To use a different destination, pair that route with its own Supervisor and VKS sessions.

## 3. Inspect the destination

In **Destination storage**, enter the **VKS application namespace** and select **Discover storage**. Read the resulting VKS claim, Supervisor claim and backing FCD columns. **Check admission** sends a server dry run for a synthetic `CnsRegisterVolume`. The Supervisor handles the request without persisting an object.

If the administrator enabled the blank-disk fixture, **Register a test disk…** offers a separate confirmation to allocate and register a new 1 GiB FCD. On success the view shows its UUID and the bound Supervisor PVC and PV. The test retains the resources for inspection. You can proceed directly to the workload scan without running this fixture. [Standalone operator SSO and registration test](3-test-operator-sso.md) · [Live registration and cleanup evidence](../scripts/tests/live-sso-registration-2026-12-01.md)

## 4. Scan, review and approve the workload

In **Workload migration**, select the source cluster, its source namespace and the destination VKS application namespace. The source namespace selector counts candidate vSphere CSI disks. **Scan source** resolves their Deployment consumers and checks the chosen route. Choose the Deployment and review its claim, capacity, filesystem and any blockers. A changed selector requires a fresh scan. If the PV omits the filesystem, enter the verified filesystem type.

The worker always checks that the adopted VKS and Supervisor bindings lead to the reviewed source FCD. Choose the additional **Content verification** you need while writers are stopped.

| Choice | Comparison |
|---|---|
| **Skip** (default) | Uses the disk identity checks alone. |
| **Deterministic file sample** | Independently selects up to eight files on each side and hashes their paths, sizes, offsets and sampled data. Reads at most 96 KiB of content per side. Changes outside the sample can go undetected. |
| **SHA-256 of a file** | Hashes the full file on each side. Supply its path relative to the PVC root. An optional expected SHA-256 also checks the source. |

Confirm an independent data backup, pause external writers and reconcilers, and check destination datastore and policy access. Choose a compatible source snapshot class when one is available. **Approve and migrate** authorizes the worker to stop the selected Deployment, retain its PV and delete the reviewed source PVC. The worker waits for detachment, registers the same FCD on the Supervisor, creates the static guest binding, checks the handoff and restores the Deployment at zero replicas. The worker uses the storage identities recorded at review. [Worker stages and verification details](2-migration-console.md#3-approve-the-cutover)

## 5. Review the run and sign off

Open **Migration runs** and select **Refresh runs** to see the last stage for this route. Expand **Run details** to inspect stage times and any source and destination digests. If an approval response was lost, check the run list before starting another cutover. For an interrupted or failed run, inspect the service's journal and storage evidence and keep the rollback assets. [Storage safeguards and recovery](../scripts/README.md#safeguards-and-recovery)

When the restore is ready, check the destination Deployment and prepare its required Secrets, ConfigMaps, Services, ServiceAccounts and other dependencies. Confirm the configuration in **Migration runs**, then select **Start destination workload**. The worker rechecks the bindings, restores the original replica count and waits for availability. A Deployment originally at zero has **Sign off at zero replicas**. The run records who approved the cutover and who signed off.
