# Supervisor Service packaging

The Carvel package can run the vSphere Client migration plug-in and the FCD handoff controller on a Supervisor. Installation values select the workloads.

## vSphere Client plug-in

Install the remote plug-in to discover volumes and run a migration from the vSphere Client. Its HTTPS endpoint serves the manifest, UI and API from one Pod. The worker stores run evidence on a PVC. The default operator group is the enrolled vCenter SSO domain's built-in Administrators group. Pairing supplies each operator's short-lived Supervisor and VKS sessions. Kubernetes checks the operator's access on the selected route. The source cluster uses its enrolled source credential. [Plug-in installation and registration](../client_plugin/INSTALL.md) · [Operator SSO probe](../../examples/3-test-operator-sso.md)

## Handoff controller

By default the package runs one controller, bound to one Supervisor hosting namespace and one destination VKS application namespace. The controller reads the Supervisor through its local service account and mounts a pre-provisioned VKS credential Secret. Configure a read-only credential that works inside the container and arrange its renewal.

The payload grants Supervisor reads of PVs, the named `kube-system` namespace and hosting-namespace PVCs, plus list and status-update access for handoffs. The VKS identity needs the reads listed in the [prototype guide](../README.md). An administrator must verify the custom service can receive these grants on the target Supervisor release.

## Render the payload locally

Run from the prototype directory. The service account and VKS credential Secret live in `namespace`. The request lives in `hostingNamespace`. Example values below are for local rendering.

```bash
ytt -f service/config -f config/fcdhandoffs.yaml \
  -v namespace=svc-fcd-handoff -v hostingNamespace=team-a \
  -v targetNamespace=orders -v vksContext=orders-vks
```

## Prepare a lab release

Build both Dockerfile targets for the destination platform. The controller image belongs in the Supervisor Service bundle and the plugin image goes to Velero on VKS. For an amd64 lab using a registry you control:

```bash
docker buildx build --platform linux/amd64 --target controller -t "$CONTROLLER_IMAGE" --push .
docker buildx build --platform linux/amd64 --target restore-plugin -t "$PLUGIN_IMAGE" --push .
```

Stage the payload outside the repository. Set `CONTROLLER_DIGEST_REF` to the published controller image including its sha256 digest. Set `BUNDLE_IMAGE` to your destination bundle repository and tag. Use ytt, kbld and imgpkg to produce the bundle and its image lock.

```bash
STAGE=$(mktemp -d)
mkdir -p "$STAGE/bundle/config" "$STAGE/bundle/.imgpkg"
cp service/config/values.yaml service/config/console.yaml service/config/plugin.yaml config/fcdhandoffs.yaml "$STAGE/bundle/config/"
sed "s|registry.example.invalid/fcd-handoff-controller:0.1.0|$CONTROLLER_DIGEST_REF|" \
  service/config/service.yaml > "$STAGE/bundle/config/service.yaml"
ytt -f "$STAGE/bundle/config" \
  -v namespace=svc-fcd-handoff -v hostingNamespace=team-a \
  -v targetNamespace=orders -v vksContext=orders-vks > "$STAGE/rendered.yaml"
kbld -f "$STAGE/rendered.yaml" --imgpkg-lock-output "$STAGE/bundle/.imgpkg/images.yml"
imgpkg push -b "$BUNDLE_IMAGE" -f "$STAGE/bundle"
```

Use the immutable bundle reference printed by imgpkg as `BUNDLE_DIGEST_REF`. Render the two-document service definition for administrator registration.

```bash
ytt -f service/installer -v bundle="$BUNDLE_DIGEST_REF" > "$STAGE/fcd-handoff-service.yaml"
```

At installation, configure the service namespace, hosting namespace, target namespace and VKS context. The default Secret name is `fcd-handoff-vks`, with a read-only VKS kubeconfig under key `kubeconfig`. Keep credentials out of the bundle and the service definition. The packaged installation installs the CRD with the kapp orphan deletion policy so uninstalling the service preserves handoff records. Choose either this path or the workstation CRD installation for a fresh lab. Verify service installation privileges, backup handoff records before uninstalling, and retain storage rollback assets until migration sign-off.

Local rendering checks the payload and installer shape. Registry publication, Supervisor acceptance and compatibility with specific VCF releases are pending live validation. [Supervisor Service authoring guide](https://vmware.github.io/vcf-services/documentation/supervisor-services/carvel/dev-guide.html) · [Carvel package tutorial](https://carvel.dev/kapp-controller/docs/v0.57.x/packaging-tutorial/)

## Optional migration console

The optional second Deployment runs discovery and the approved migration with its own credentials and a persistent journal. Build the console image from the **method directory** so the image includes the original Bash script. From the prototype directory:

```bash
docker buildx build --platform linux/amd64 -f console/Dockerfile \
  -t "$CONSOLE_IMAGE" --push ..
```

To include it in the image lock, render the staged payload with `--data-value-yaml consoleEnabled=true -v consoleImage="$CONSOLE_DIGEST_REF"` before running kbld. Use the same immutable image reference and `consoleEnabled: true` at installation. The default payload runs the read-only handoff controller.

In the service namespace, provision a writable filesystem PVC named `fcd-console-evidence` and a Secret named `fcd-console-access`. The Secret contains `console.json` and the kubeconfig files its profiles reference under `/access/`. Set `controllerBinary` to `/usr/local/bin/fcd-handoff` and `handoffMode` to `supervisor`. Each destination profile must match its installed controller's VKS context, VKS application namespace and Supervisor hosting namespace. Use credentials that function in the container. The original controller uses its separate VKS reader credential.

For source discovery, grant read access to the vSphere `CSIDriver` and list access to PVs. With restricted listing, the console can enumerate PVCs in the configured source namespace and read their individual PVs. Migration needs workload and consumer reads, Deployment patch, snapshot and Velero backup creation and the script's guarded PV/PVC operations. The Supervisor credential needs hosting namespace and storage reads, PVC admission dry-run and registration and handoff create/get. VKS needs storage and workload reads, PV/PVC creation, Velero status request and restore create/get, backup reads and Deployment patch. Both optional content checks also need reader Pod create/get/log/delete on each application cluster. Scope namespaced permissions to the selectable application namespaces. Grant port-forward access only to trusted migration operators.

```bash
kubectl --kubeconfig="$SUPERVISOR_KUBECONFIG" --context="$SUPERVISOR_CONTEXT" \
  -n "$SERVICE_NAMESPACE" port-forward deployment/fcd-migration-console 8765:8765
```

Open `http://127.0.0.1:8765`. The listener is loopback-only. The RWX/multi-replica deployment case is outside this prototype. [Operator walkthrough](../../examples/2-migration-console.md) · [Example console configuration](../console/example.json)
