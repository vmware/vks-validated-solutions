# Test discovery and FCD registration with operator SSO

This lab probe runs against a Supervisor and one of its VKS clusters using the signed-in operator's Kubernetes permissions. It can reuse two already-issued WCP sessions or sign in with one vCenter SSO user. It reads no kubeconfig and writes no Kubernetes credentials to disk. The default operation is read-only discovery. Python 3.10 or later is required.

## 1. Discover the destination

From the repository root, select the Supervisor login URL, its hosting vSphere Namespace and a VKS application namespace. Set `SUPERVISOR_CA` to a trusted PEM bundle or the endpoint certificate obtained from the authenticated vCenter. The lab used the `tls_endpoint_certificate` field of `GET /api/vcenter/namespace-management/clusters/{cluster}`. Omit `--supervisor-ca` if system trust covers the endpoint.

```bash
cd vSphere-CSI-K8s-to-VKS/prototype
export SUPERVISOR=https://supervisor.example.test
export SUPERVISOR_CA=/path/to/supervisor.pem
export HOSTING_NS=team-a
export APP_NS=orders
export SSO_USER=operator@example.test

route=(--supervisor "$SUPERVISOR" --supervisor-ca "$SUPERVISOR_CA"
       --namespace "$HOSTING_NS" --target-namespace "$APP_NS")
python3 -m sso_probe.probe "${route[@]}" --sso-user "$SSO_USER"
```

The probe prompts for the SSO password. It discovers VKS clusters in the hosting namespace and selects the sole match. If it finds several, add `--cluster <name>` to `route`. The Supervisor's WCP login service issues a session for the named guest and supplies its public CA. The probe checks the guest endpoint against the Supervisor's Cluster API record and asks each Kubernetes API which user it authenticated. For bound vSphere CSI claims it follows the VKS PV, Supervisor PVC, Supervisor PV and FCD. The output lists unresolved bindings for inspection. [Broadcom's WCP login and guest scoping](https://knowledge.broadcom.com/external/article/459419/vks-supervisor-token-export-wcplogin-fai.html)

**Already-issued sessions.** A trusted caller can provide `VKS_PROBE_SUPERVISOR_TOKEN` and `VKS_PROBE_GUEST_TOKEN` to the process. Omit `--sso-user` and pin the guest URL and trust bundle. The tokens must belong to the same operator and be issued for their respective APIs. Keep tokens out of arguments and shell history.

```bash
auth=(--guest-api "$VKS_API" --guest-ca "$VKS_CA")
python3 -m sso_probe.probe "${route[@]}" "${auth[@]}"
```

The examples below reuse `auth`. To run them with a fresh SSO login instead, set `auth=(--sso-user "$SSO_USER")`. This probe tests inherited Kubernetes permissions for either credential mode. Passing a session from the embedded vSphere Client into a third-party plug-in remains a separate integration.

## 2. Exercise registration admission

```bash
python3 -m sso_probe.probe "${route[@]}" "${auth[@]}" --dry-run
```

The probe checks the operator's right to create a namespaced `CnsRegisterVolume` and submits one with `dryRun=All` and a synthetic disk UUID. A successful response proves the API admitted the request. Controller reconciliation requires a real disk and a persisted request.

## 3. Register a new blank FCD

The live option uses `govc` to create one empty 1 GiB FCD on a datastore compatible with a storage policy assigned to the hosting namespace. Set `GOVC_URL` to the selected vCenter and configure its normal credentials and TLS trust, including `GOVC_TLS_CA_CERTS` if needed. This vCenter login is used only to prepare the fixture. The operator's Supervisor session submits the registration. The command accepts no existing disk ID.

```bash
python3 -m sso_probe.probe "${route[@]}" "${auth[@]}" --register \
  --vcenter "$GOVC_URL" --datastore "$DATASTORE_INVENTORY_PATH" \
  --storage-policy "$POLICY_UUID" --evidence-dir "$NEW_EVIDENCE_DIRECTORY"
```

Choose a new private evidence directory outside the repository. The test records the allocation intent, the UUID returned by vCenter, the submitted manifest and the created registration UID. It reports success only after the CNS controller sets `status.registered`, both Supervisor objects are bound, the PV refers to the observed PVC UID and its CSI handle matches the new FCD. It does not create guest objects or mount the disk.

The run leaves its fixture available for inspection. In the live test the PV had reclaim policy `Delete`, the registration's owner reference matched the PVC UID, and no guest PV used the test PVC. Deleting that one PVC with UID and resourceVersion preconditions reclaimed the registration, PV and disk. Check those relationships against `verified.json` before cleanup and confirm the FCD is absent in vCenter afterwards. If the controller fails, inspect the registration named in `created.json` and its `status.error` before starting another run. A controller can keep retrying a persisted request. [Live registration and cleanup results](../scripts/tests/live-sso-registration-2026-12-01.md)
