# Install the VKS Migrations vSphere Client plug-in

The plug-in runs in a single Pod in a Supervisor Service namespace. vCenter retrieves the remote manifest over HTTPS from the Service's load balancer. Give that endpoint a stable DNS name reachable from vCenter and from the operator workstation used for SSO pairing. Issue a certificate for that name, with any intermediate certificates in the served chain. The Pod needs outbound HTTPS to the enrolled vCenter, Supervisor, VKS and any configured source Kubernetes API.

The tested vCenter 9.0.2 installation uses Supervisor Service `0.2.2` and extension `0.1.1`. The service definition combines the original digest-pinned GHCR bundle with the corrected public manifest, journal startup code and pairing panel. The original `0.2.0` offline and registry bundles alone serve a manifest rejected by this Client. Use the corrected service definition or build the updated source at a new service version. [Installation test](../../scripts/tests/live-client-plugin-install-2026-12-01.md)

## 1. Publish the Supervisor Service bundle

### Install a version published by GitHub Actions

Download `service.yaml` from the release workflow's `vks-migrations-service-<git-tag>` artifact. Add the file under **Supervisor Management → Services**. It pins the published bundle by digest. For a private GHCR package, configure the Supervisor to pull from `ghcr.io` with an account that can read the package and a classic personal access token with `read:packages`. Set `pluginEnabled: true`, `handoffEnabled: false`, and `namespace` to the allocated service namespace. Continue with TLS, storage and route enrollment below. [GitHub registry authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry#authenticating-to-the-container-registry)

The bundle fetch and the Pod image pull use separate credentials on the tested 9.0.2 Supervisor. If the bundle reconciles but the Pod reports an anonymous GHCR pull, create a `kubernetes.io/dockerconfigjson` Secret in the allocated service namespace from a Docker config containing the read-only GHCR login. Add that Secret to the workload service account's `imagePullSecrets`, preserving existing entries. A newly created Pod picks up the change.

### Publish future versions with GitHub Actions

The workflow publishes to `ghcr.io/<repository-owner>/vks-migrations` using the job's `GITHUB_TOKEN`. To publish to the existing private `darkmesh-b/vks-migrations` package, use a repository owned by `darkmesh-b`. In the package's **Settings → Manage Actions access**, grant that repository **Write**. Enable Actions on the publishing repository and commit the workflow and prototype sources there. Running the workflow in the upstream `vmware` repository targets the `vmware` registry namespace. [GitHub package access settings](https://docs.github.com/en/packages/learn-github-packages/configuring-a-packages-access-control-and-visibility#ensuring-workflow-access-to-your-package)

Set `serviceVersion` in [installer/values.yaml](../service/installer/values.yaml) to a version unused in both the registry and the target Supervisor Service catalog. For a new plug-in version, update `VERSION` in [register.py](register.py). Push a Git tag matching `vks-migrations-v<SERVICE_VERSION>` on the release commit, for example `vks-migrations-v0.2.3` for service version `0.2.3`. The workflow publishes the Linux/amd64 image and Carvel bundle, records their digests in the job summary, and uploads the rendered Supervisor installer. [Release workflow](../../../../.github/workflows/publish-vks-migrations.yml)

### Import the prepared offline release

The `.imgpkg.tar` file contains the Supervisor Service bundle and its Linux/amd64 plug-in image. From the release directory, set `PRIVATE_REPO` to a new repository that the Supervisor can pull from. Authenticate `imgpkg` to that registry and run the following commands. The release includes the `installer/` templates for `ytt`. [Carvel offline workflow](https://carvel.dev/imgpkg/docs/v0.49.x/air-gapped-workflow/)

```bash
set -e
PRIVATE_REPO=registry.example.test/migrations/fcd-client-service
shasum -a 256 -c fcd-client-supervisor-service-0.2.0.imgpkg.tar.sha256
imgpkg copy --tar fcd-client-supervisor-service-0.2.0.imgpkg.tar --to-repo "$PRIVATE_REPO"
BUNDLE_DIGEST_REF=$(imgpkg tag resolve -i "$PRIVATE_REPO:0.2.0")
ytt -f installer -v bundle="$BUNDLE_DIGEST_REF" > service.yaml
```

In **Supervisor Management → Services**, add `service.yaml` and install version `0.2.0` on the selected Supervisor. Use the values below and substitute the allocated service namespace. For the offline release, keep the default `pluginImage` value. It is the lookup key in the bundle's image lock. During installation, `kbld` resolves that key to the plug-in digest in `PRIVATE_REPO`. Continue with TLS and route enrollment below.

```yaml
namespace: svc-example
handoffEnabled: false
pluginEnabled: true
```

### Build a bundle from the source checkout

Run from `vSphere-CSI-K8s-to-VKS/prototype`. Use a registry and repository that the Supervisor can pull from. Set `PLUGIN_IMAGE` and `BUNDLE_IMAGE` to separate image names including their release tags. The following commands publish to that registry.

```bash
set -e
docker buildx build --platform linux/amd64 --target client-plugin \
  -f console/Dockerfile -t "$PLUGIN_IMAGE" --push ..
PLUGIN_DIGEST_REF=$(imgpkg tag resolve -i "$PLUGIN_IMAGE")

STAGE=$(mktemp -d)
mkdir -p "$STAGE/bundle/config" "$STAGE/bundle/.imgpkg"
cp service/config/*.yaml config/fcdhandoffs.yaml "$STAGE/bundle/config/"
ytt -f "$STAGE/bundle/config" -v namespace=svc-example \
  --data-value-yaml handoffEnabled=false --data-value-yaml pluginEnabled=true \
  -v pluginImage="$PLUGIN_DIGEST_REF" > "$STAGE/rendered.yaml"
kbld -f "$STAGE/rendered.yaml" --imgpkg-lock-output "$STAGE/bundle/.imgpkg/images.yml"
imgpkg push -b "$BUNDLE_IMAGE" -f "$STAGE/bundle"
BUNDLE_DIGEST_REF=$(imgpkg tag resolve -i "$BUNDLE_IMAGE")
ytt -f service/installer -v bundle="$BUNDLE_DIGEST_REF" > "$STAGE/service.yaml"
```

In **Supervisor Management → Services**, add the service definition in `$STAGE/service.yaml`, then install the version recorded in that definition on the selected Supervisor. Set `namespace` to the service namespace allocated by the Supervisor. The installed service's details show its name. If the namespace is first displayed while the service reconciles, update the installation values to match it. Use the same plug-in digest used to build the bundle. This configuration installs the plug-in Deployment and its HTTPS Service.

```yaml
namespace: svc-example
handoffEnabled: false
pluginEnabled: true
pluginImage: registry.example.test/migrations/client@sha256:<published-digest>
```

The package uses Carvel's standard OCI bundle, image lock and two-document service definition. [Supervisor Service authoring guide](https://vmware.github.io/vcf-services/documentation/supervisor-services/carvel/dev-guide.html)

## 2. Supply TLS, storage and route enrollment

Use the platform-admin installation context to create the following objects **in the allocated service namespace**. The Pod waits for its referenced objects. The runtime verifies both Kubernetes API identities before allowing a user to operate on an enrolled route.

Keep the private enrollment file, certificate bundles and service key outside this repository. A minimal `enrollment.json` for one destination looks like this. Copy the vCenter instance UUID from `govc about -json` on the intended vCenter, preserving its original letter case. Enroll the actual guest Cluster API endpoint and CA. The built-in Administrators group in `ssoDomain` is enabled by default. To extend access, supply a top-level `operatorGroups` array of domain-qualified SSO group names.

```json
{
  "vcenter": "https://vc.example.test",
  "vcenterGuid": "648031fd-93cb-4ea6-81ed-5a4ce24b47bb",
  "ssoDomain": "vsphere.local",
  "vcenterCA": "/config/vcenter.pem",
  "supervisor": "https://supervisor.example.test",
  "supervisorCA": "/config/supervisor.pem",
  "pairing": {
    "pluginURL": "https://plugin.example.test",
    "pluginCA": "~/vks-migrations/certs/plugin-ca.pem",
    "supervisorCA": "~/vks-migrations/certs/supervisor.pem"
  },
  "routes": [{
    "id": "orders",
    "hostingNamespace": "team-a",
    "cluster": "orders-vks",
    "guestAPI": "https://orders.example.test:6443",
    "guestCA": "/config/orders.pem"
  }]
}
```

For a copyable pairing command, set `pairing.pluginURL` to the HTTPS origin used to register the manifest, for example `https://plugin.example.test`. The two CA paths inside `pairing` refer to files on the **operator's workstation**. Distribute those public certificates at the indicated paths, or omit the corresponding field when the workstation already trusts that endpoint. An installation that omits `pairing` still issues codes for its existing pairing helper.

With the certificate files in a private directory on the installation workstation, create the two service Secrets. The `plugin.json` key inside the config Secret contains the private enrollment file. The public `/plugin.json` URL serves the SDK manifest.

```bash
svc=(kubectl --kubeconfig "$INSTALL_KUBECONFIG" --context "$INSTALL_CONTEXT" -n "$SERVICE_NAMESPACE")
"${svc[@]}" create secret tls fcd-client-plugin-tls --cert="$TLS_CHAIN" --key="$TLS_KEY"
"${svc[@]}" create secret generic fcd-client-plugin-config \
  --from-file=plugin.json="$PRIVATE/enrollment.json" \
  --from-file=vcenter.pem="$PRIVATE/vcenter.pem" \
  --from-file=supervisor.pem="$PRIVATE/supervisor.pem" \
  --from-file=orders.pem="$PRIVATE/orders.pem"
"${svc[@]}" create -f "$PRIVATE/plugin-state-pvc.yaml"
"${svc[@]}" rollout status deployment/fcd-client-plugin --timeout=5m
"${svc[@]}" get service fcd-client-plugin
```

For `plugin-state-pvc.yaml`, request a new filesystem claim using a storage class available in the service namespace. The journal and migration evidence survive Pod replacement. Size the claim for the expected run history. The Pod runs as UID and filesystem group 65532, with `fsGroupChangePolicy: OnRootMismatch`. Kubernetes normally grants the Pod group read access to mounted Secret files. The worker creates its private evidence directories beneath the journal mount.

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: fcd-client-plugin-state
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: your-service-storage-class
  resources:
    requests: {storage: 1Gi}
```

For application migration, set the package value `pluginSourcesSecret` to a Secret with the enrolled source kubeconfig files. It is mounted read-only at `/sources`. The process writes temporary operator-scoped destination access material under a memory-backed `/tmp`. For the optional blank-disk registration test, configure `datastore` and `storagePolicy` for the route and set `pluginFixtureSecret` to a Secret with keys `GOVC_USERNAME` and `GOVC_PASSWORD`. Those credentials prepare the test FCD. The paired user's Supervisor identity submits the registration. Both optional Secret names default to empty. [Workload enrollment and operator walkthrough](../../examples/4-vsphere-client-plugin.md)

## 3. Register the manifest

Set DNS to the Service's load-balancer endpoint. Run from the prototype directory on an administration workstation. The preview fetches the manifest, verifies hostname and TLS trust, compares its contents with this release, and prints the proposed extension record. Pass `--manifest-ca` for a private issuing CA.

```bash
remote=(--manifest-url "https://$PLUGIN_DNS/plugin.json" --manifest-ca "$PRIVATE/plugin-ca.pem"
        --contact "$PLUGIN_CONTACT_EMAIL")
python3 -m client_plugin.register "${remote[@]}"
python3 -m client_plugin.register "${remote[@]}" --apply --config "$PRIVATE/enrollment.json" \
  --vcenter-ca "$PRIVATE/vcenter.pem" --user "$VCENTER_INSTALL_USER"
```

The apply command prompts for the installer's password, checks the vCenter GUID against the enrollment, and calls `ExtensionManager.RegisterExtension` for `org.vksmigrations.fcd` with the full verified server certificate. The installer needs `Extension.Register`. An existing registration with that key stops the command. Certificate replacement requires the administrator to update the registered server certificate through the normal plug-in lifecycle. A stable load-balancer IP also worked on vCenter 9.0.2 with that IP in the certificate's subject alternative names. [vCenter registration API](https://developer.broadcom.com/xapis/virtual-infrastructure-json-api/latest/sdk/vim25/release/ExtensionManager/moId/RegisterExtension/post/) · [Remote plug-in TLS guidance](https://blogs.vmware.com/code/2023/11/15/vsphere-security-strong-mode-and-its-impact-on-vsphere-client-plugins/)

In the hosting vSphere Client, inspect **Administration → Solutions → Client Plugins** for the deployment status, then open **VKS Migrations**. To decommission the plug-in, identify the key and registered URL with `govc extension.info -json org.vksmigrations.fcd` on the selected vCenter. Unregister that key with `govc extension.unregister org.vksmigrations.fcd` before uninstalling its Supervisor Service. Retain the separately provisioned journal PVC until run history and recovery evidence have been reviewed.
