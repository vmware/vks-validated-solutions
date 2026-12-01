# Supervisor-hosted vSphere Client plug-in installation, 1 December 2026

The plug-in ran in a Supervisor Service namespace on vCenter 9.0.2 build 25148086. vCenter downloaded the remote manifest over HTTPS from the service load balancer and its Client deployment task succeeded for extension `org.vksmigrations.fcd` version `0.1.1`. The vSphere Client displays the version as `0.1.1.0`.

The Supervisor reported current and desired service version `0.2.1` with status `CONFIGURED`. The signed-in Client displayed the remote extension as **Deployed** and opened its application. The installed package pins the published `0.2.0` OCI bundle and its image by digest. Its package-managed ConfigMap supplies the corrected SDK manifest and journal code. After the upgrade, the service had one ready replica, the original bound journal and the original HTTPS endpoint. The installer used for this test has SHA-256 `8acc5fcbd1e3a39f39c02b9f118470d3f52a885ee3082db52c32e6509d9d7418`.

## Signed-in operator checks

The vSphere Client loaded its own HTML SDK into the plug-in frame. The backend accepted the real user's Client session, and the pairing helper obtained Supervisor and VKS sessions for that identity. **Discover storage** found two VKS claims in the selected destination application namespace and resolved each to a backing FCD. It also reported twelve claims in the Supervisor hosting namespace.

**Check admission** submitted a `CnsRegisterVolume` through the paired operator's Supervisor session with `dryRun=All`. The UI confirmed admission. This exercise allocated no disk and persisted no registration.

**Workload migration → Scan source** returned the expected `orders` Deployment as the sole choice in the enrolled vanilla application namespace. The operator disconnected after discovery. No workload was quiesced, claim released or disk adopted during this installation test. All 23 plug-in tests and 22 console tests passed without skips.

## Pairing command update

The Supervisor subsequently reported service version `0.2.2` configured on the same endpoint. Its enrollment includes the workstation-facing HTTPS origin and the two public CA file paths used by the lab helper. The service served the revised pairing panel over verified TLS. The Chrome fixture exercised a complete shell command with the enrolled URL, a domain-qualified username and quoted CA paths. It also checked the system-trust configuration and the helper prompt for older enrollments. All 26 plug-in Python tests passed.

A fresh signed-in vSphere Client tab displayed the registered service URL and both workstation CA paths. The pairing CLI used those displayed arguments with that tab's one-time code and successfully connected the operator to the destination cluster.

## Installation findings

- The Carvel package fetched its bundle from private GHCR using a Supervisor registry configuration. The workload needed a separate read-only image pull Secret in its service namespace. Its Deployment runs one non-root replica and writes migration evidence to a dedicated 1 GiB vSAN PVC.
- The workstation installer verified the endpoint certificate, manifest and enrolled vCenter identity. Registration through VI/JSON required typed `ExtensionServerInfo` and `ExtensionClientInfo` records. The HTTPS leaf included the load-balancer IP as an IP subject alternative name.
- The first deployment downloaded the manifest and then failed validation. The 9.0 SDK accepts three-part versions for the manifest and its API requirement. Updating both fields to `1.0.0` and updating the enrolled extension triggered a successful download and deployment. [vSphere Client 9.0 SDK and remote plug-in manifest reference](https://developer.broadcom.com/sdks/vsphere-client-sdk/9.0)
- A restart exposed group permissions on the remounted evidence volume. The plug-in now verifies that its UID owns the journal directory and restores mode `0700` before opening the worker. Regression checks cover reopening existing data and refusing a symlink or foreign owner.

## Source enrollment and test scope

The vanilla source uses a dedicated time-limited service account. It is scoped to the enrolled application for cutover and to a read-only volume mount for optional verification readers. Pod log access covers the application namespace because reader names are generated per run. Server-side admission accepted both reader templates. The worker removed a synthetic terminal reader with UID and resourceVersion preconditions. The test did not mount the application's disk.

The earlier blank-disk registration and isolated cutover attempt used a workstation-hosted backend. The cutover stopped at source snapshot protection. Those results are recorded separately. [Earlier validation](live-client-plugin-2026-12-01.md) · [Operator walkthrough](../../examples/4-vsphere-client-plugin.md)
