# HashiCorp Vault on vSphere Kubernetes Service

This repository contains a proof-of-concept installation of HashiCorp Vault on VMware vSphere Kubernetes Service (VKS). This repository leverages Helm to install Vault.

This installation uses self-signed certificates for internal Raft communication and Vault connections, and it is not intended as an enterprise ready installation. While the `raft-values.yaml` file does adhere to security best practices, it is not intended for a production installation, and you should follow the official HashiCorp Vault documentation.

This documentation and all accompanying code, scripts, and manifests are provided **"AS IS" WITHOUT WARRANTY OF ANY KIND**, either expressed or implied, including but not limited to the implied warranties of merchantability, fitness for a particular purpose, or non-infringement. The entire risk as to the quality, execution, and performance of these steps is borne entirely by you. In no event shall the authors be liable for any damages, system failures, data loss, or production outages resulting from the use of this guide. Use these materials at your own discretion.

## Test Environment
- vSphere 9.1.1 (Should work on 8.0u3i or later)
- VKS 3.8 (Should work on any supported VKS version)
- Kubernetes 1.36.4 (refer to Vault documentation for supported versions)
- Cert-Manager 1.21.1
- Antrea CNI
- Self-Signed cluster-issuer and certificate for internal Vault communication and Web UI

## Repository Manifests

| File | Description | Required? |
| --- | --- | --- |
| `01-example-vks-cluster.yaml` | Example VKS cluster manifest with Cert-Manager addon | Optional |
| `02-vault-namespace.yaml` | Creates the `vault` namespace | Yes |
| `03-vault-self-signed-issuer.yaml` | cert-manager ClusterIssuer for internal Raft TLS | Yes |
| `04-devwebapp.yaml` | Test application for secret injection validation | Optional |
| `raft-values.yaml` | Custom Helm values for Vault HA cluster | Yes |

## Prerequisites

- vSphere / VCF environment with Supervisor enabled
- Helm

## Installation

### Create VKS Cluster 

An example VKS cluster manifest is provided in the repository with the cert-manager addon.  You can choose to use this for testing or create your own and add cert-manager.

1. Create VKS cluster with cert-manager addon. (optional)
```bash
kubectl apply -f 01-example-vks-cluster.yaml
```

### Create Vault Namespace

1. Create the namespace for the vault install.  Includes required label for the default pod security admission (PSA) which is enabled by default.

```bash
kubectl apply -f 02-vault-namespace.yaml
```

### Add Helm Repository

1. Add the Hashicorp helm repository and update. 

```bash
helm repo add hashicorp https://helm.releases.hashicorp.com
helm repo update
```

2. View available versions

```bash
helm search repo hashicorp/vault --versions

NAME                       CHART          VERSION   APP VERSION     DESCRIPTION
hashicorp/vault            0.35.0         2.2.2                     Official HashiCorp Vault Chart
hashicorp/vault            0.34.1         2.0.4                     Official HashiCorp Vault Chart
hashicorp/vault            0.34.0         2.0.3                     Official HashiCorp Vault Chart
hashicorp/vault            0.33.0         2.0.2                     Official HashiCorp Vault Chart
```

### Install Vault using Vault Helm Chart
You have the option of deploying a vault for testing using either the default (standalone) or raft (high availability) architecture.  Select the desired method from the options below.

#### Option 1 - Default (standalone) mode with file storage backend on single pod

1. Install the latest version of the Vault Helm using the default configuration and enabling the web UI and loadbalancer.

```bash
helm install vault hashicorp/vault --namespace vault \
 --set='ui.enabled=true' \
 --set='ui.serviceType=LoadBalancer'
```

2. Get pods in the `vault` namespace.

```bash
kubectl get pods  -n vault

NAME                                  READY   STATUS    RESTARTS   AGE
vault-0                               0/1     Running   0          16m
vault-agent-injector-c47f7d4d-n5wbm   1/1     Running   0          16m
```

>[!Note]
> The vault-0 pod deployed runs a Vault server and reports that it is Running but that it is not ready (0/1). This is because the status check defined in a readinessProbe returns a non-zero exit code.]

The `vault-agent-injector` pod deployed is a Kubernetes Mutation Webhook Controller. The controller intercepts pod events and applies mutations to the pod if specific annotations exist within the request.

3. Retrieve the status of the Vault on vault-0 pod.

```bash
kubectl exec vault-0 -n vault -- vault status
Key                       Value
---                       -----
Seal Type                 shamir
Initialized               false
Sealed                    true
Total Shares              0
Threshold                 0
Unseal Progress           0/0
Unseal Nonce              n/a
Version                   2.2.2
Build Date                2026-11-11T13:53:02Z
Storage Type              file
HA Enabled                false
command terminated with exit code 2
```

#### Option 2 - Raft (HA) Example

An example RAFT (HA) values file `raft-values.yaml` with appropriate hardening and configuration is provided. Consult the [Vault HA documentation](https://developer.hashicorp.com/vault/docs/concepts/ha) for specific configuration options.  

>[!Note]
>Based on the output of the `helm search` command, update your `raft-values.yaml` with the correct app version to match the chart version you are installiing.  We are using chart 0.35.0 which correlates to version 2.2.2.

1. Create self-signed TLS issuer and secret for internal RAFT communication and external LB.

>[!Note]
> For testing you can use the default values in `03-vault-self-signed-issuer.yaml`. But if desired, change the `vault.example.com` value in the `dnsNames` section to the FQDN you wish to use for the vault UI.

```bash
kubectl apply -f 03-vault-self-signed-issuer.yaml
```

2. Adjust `raft-values.yaml` helm values file.
- Update the server.image.tag: "2.2.2" to match the desired chart version you will install.
- Replace all instances of `<your-storage-class-name>` with the correct storageclass for your cluster.
- If you changed the `vault.example.com` FQDN in step 1, change all instances to match.

3. Install Vault Raft with raft-values.yaml helm values file.

```bash
helm install vault hashicorp/vault --version 0.35.0 --values raft-values.yaml --namespace vault
```

4. Get all the pods in the vault namespace.

```bash
kubectl get pods -n vault

NAME                                  READY   STATUS    RESTARTS   AGE
vault-0                               0/1     Running   0          23m
vault-1                               0/1     Running   0          23m
vault-2                               0/1     Running   0          23m
vault-agent-injector-c47f7d4d-n5wbm   1/1     Running   0          23m
```

>[!Note] 
>Immediately after installing, if you check `kubectl get po -n vault`, the Vault pods will show as `0/1 READY`. This is expected behavior; they will fail their readiness probes until they are initialized and unsealed in the next section.

5. Retrieve the status of Vault on the vault-0 pod.

```bash
kubectl exec vault-0 -n vault -- vault status

Key                                Value
---                                -----
Seal Type                          shamir
Initialized                        false
Sealed                             true
Total Shares                       0
Threshold                          0
Unseal Progress                    0/0
Unseal Nonce                       n/a
Version                            2.2.2
Build Date                         2026-11-11T13:53:02Z
Storage Type                       raft
Removed From Cluster               false
HA Enabled                         true
command terminated with exit code 2
```

## Initialization and Unsealing Vault

### Initialize Vault-0

1. Use Vault CLI to Initialize Vault.

```bash
kubectl exec -i vault-0 -n vault -- vault operator init -key-shares=1 -key-threshold=1 -format=json > vault-keys.json
```

>[!Note]
>In testing we are using --key-shares=1 and --key-threshold=1.  By default, if you omit these parameters, Vault will use --key-shares=5  and --key-threshold=3 which is more secure.

>[!IMPORTANT]
>Securely store vault-keys.json file which contains the unseal keys and root_token. If you lose these, you will lose access to Vault.

### Unseal Raft Nodes

1. You must unseal each node in the Vault cluster using 1 `unseal_keys_b64` key from the vault-keys.json file.  Use the Vault CLI to Unseal all Vault Pods.

#### Vault-0 (Active Leader)

```bash
kubectl exec -i vault-0 -n vault -- vault operator unseal $(jq -r '.unseal_keys_b64[0]' vault-keys.json)
```
```text
#Expected Output after Final Unseal

Key                     Value
---                     -----
Seal Type               shamir
Initialized             true
Sealed                  false
Total Shares            1
Threshold               1
Version                 2.2.2
Build Date              2026-11-11T13:53:02Z
Storage Type            raft
Cluster Name            vault-raft01
Cluster ID              44e85d0c-a34c-1d5f-fe2c-487e6992e80d
Removed From Cluster    false
HA Enabled              true
HA Cluster              https://vault-0.vault-internal:8201
HA Mode                 active
Active Since            2026-12-03T15:58:19.002408721Z
Raft Committed Index    38
Raft Applied Index      38
```

#### Raft Install Only: Unseal vault-1 and vault-2 pods

```bash
kubectl exec -i vault-1 -n vault -- vault operator unseal $(jq -r '.unseal_keys_b64[0]' vault-keys.json)
kubectl exec -i vault-2 -n vault -- vault operator unseal $(jq -r '.unseal_keys_b64[0]' vault-keys.json)
```
Expected Output for vault-1 and vault-2 (truncated)
```text
Seal Type               shamir
Initialized             true                  <---- Initialized True
Sealed                  false                 <---- Sealed False
```

### Verify Pod Readiness

1. Verify all pods are READY 1/1 and Running Status.  

>[!Note]
>If you performed the default (standalone) install you will only see `vault-0` and `vault-agent-injector` pods.

```bash
kubectl get po -n vault

NAME                                   READY   STATUS    RESTARTS   AGE
vault-0                                1/1     Running   0          27m
vault-1                                1/1     Running   0          27m
vault-2                                1/1     Running   0          27m
vault-agent-injector-c94798c8d-22sj8   1/1     Running   0          27m
```

### Raft Install Only - Verify Raft Peers

1. Create a variable for the root_token.

```bash
ROOT_TOKEN=$(cat vault-keys.json | jq -r ".root_token")
```

2. List peers in Raft Cluster

```bash
kubectl exec -it vault-0 -n vault -- env VAULT_TOKEN=$ROOT_TOKEN vault operator raft list-peers

Node       Address                        State       Voter
----       -------                        -----       -----
vault-0    vault-0.vault-internal:8201    leader      true
vault-1    vault-1.vault-internal:8201    follower    true
vault-2    vault-2.vault-internal:8201    follower    true
```
### Enable Audit Logging (raft-values.yaml sets audit storage enabled but you need to enable audit file)

1. Create a variable for the root_token.

```bash
ROOT_TOKEN=$(cat vault-keys.json | jq -r ".root_token")
```

2. Enable audit logging and log file path.

```bash
kubectl exec -it vault-0 -n vault -- env VAULT_TOKEN=$ROOT_TOKEN vault audit enable file file_path=/vault/audit/vault_audit.log
```

3. Verify logging is enabled.

```bash
 kubectl exec -it vault-0 -n vault -- ls -la /vault/audit/

drwxrwsr-x    3 root     vault         4096 Oct 23 14:22 .
drwxr-xr-x    1 vault    vault         4096 Oct 22 23:14 ..
drwxrws---    2 root     vault        16384 Oct 22 23:14 lost+found
-rw-------    1 vault    vault         1624 Oct 23 14:22 vault_audit.log
```

>[!Note]
>The configuration is automatically replicated to vault-1 and vault-2 and would activate if a node is promoted to leader

### Verify Vault Web UI

1. Get vault-ui service.

```bash
kubectl get svc vault-ui -n vault

NAME                       TYPE           CLUSTER-IP       EXTERNAL-IP      PORT(S)             AGE
vault-ui                   LoadBalancer   10.98.221.73     192.168.150.19   8200:31087/TCP      10m
```

2. Curl vault-ui service IP

```bash
curl -vv -i -k https://192.168.150.19:8200
```

You can now log into the Web UI using the `root_token` found in the `vault-keys.json` file.
https://192.168.150.19:8200

## Workload Testing

### Vault Base Configuration (Enable Audit, KV Engine, Policy, Auth)

This section covers enabling the KV V2 engine, creating a sample secret, enabling Kubernetes Auth, and creating an application policy and role. This sets the foundation for testing and is **NOT INTENDED** as a production example.

1. Login to vault-0 with root_token from `vault-keys.json`:

```bash
kubectl exec -it vault-0 -n vault -- vault login $ROOT_TOKEN
```

2. Enable KV V2 engine.

```bash
kubectl exec -it vault-0 -n vault -- vault secrets enable -path=secret kv-v2
```

3. Create a sample secret at path secret/devwebapp/config with a username and password.

```bash
kubectl exec -it vault-0 -n vault -- vault kv put secret/devwebapp/config username="user123" password="itsasecret"
```

4. Verify the secret was created correctly.

```bash
kubectl exec -it vault-0 -n vault -- vault kv get secret/devwebapp/config
```

5. Enable Kubernetes Authentication.

```bash
kubectl exec -it vault-0 -n vault -- vault auth enable kubernetes
```

5. Configure Kubernetes authentication using the Kubernetes API server as our endpoint.  Other auth methods are described in the [documentation](https://developer.hashicorp.com/vault/api-docs/auth/kubernetes).

```bash
kubectl exec -it vault-0 -n vault -- vault write auth/kubernetes/config \
    kubernetes_host="https://kubernetes.default.svc:443"
```

6. Create a policy to allow read capability of the secrets.

```bash
kubectl exec -i vault-0 -n vault -- vault policy write devwebapp - <<EOF
path "secret/data/devwebapp/config" {
  capabilities = ["read"]
}
EOF
```

7. Create a Kubernetes authentication role.

```bash
kubectl exec -it vault-0 -n vault -- vault write auth/kubernetes/role/devwebapp \
    bound_service_account_names=internal-app \
    bound_service_account_namespaces=default \
    policies=devwebapp \
    ttl=24h
```

### Deploy the devwebapp test application

1. Copy the TLS secret to the `default` namespace. This is required to allow the Vault Agent sidecar to validate the self-signed certificate.

```bash
kubectl get secret vault-tls-secret -n vault -o json | \
  jq 'del(.metadata.namespace, .metadata.uid, .metadata.resourceVersion, .metadata.creationTimestamp)' | \
  kubectl apply -n default -f -
```

2. Deploy the test app in the default namespace.

```bash
kubectl apply -f 04-devwebapp.yaml
```

3. Verify the Pod is running (2/2 containers ready) and the secret was populated.  If the pod stays in init stage reference the troubleshooting section.

```bash
kubectl get po

NAME               READY   STATUS    RESTARTS   AGE
vault-agent-test   2/2     Running   0          30s
```

5. Validate secret was written.

```bash
kubectl exec --stdin=true --tty=true devwebapp --container=devwebapp \
   -- cat /vault/secrets/credentials.txt
```
```text
# Expected output

data: map[password:itsasecret username:user123]
metadata: map[created_time:2026-12-03T16:30:35.794892731Z custom_metadata:<nil> deletion_time: destroyed:false version:1]
```

## Troubleshooting

**Error: INSTALLATION FAILED: conflict occurred while applying object**

If you receive a webhook conflict error (e.g., `conflict with "vault-k8s" using admissionregistration.k8s.io/v1`), it is typically caused by a leftover webhook from a previous installation.

```bash
kubectl delete mutatingwebhookconfiguration vault-agent-injector-cfg
helm delete vault -n vault
helm install vault hashicorp/vault --values helm-values.yaml --namespace vault
```

**Pod stays in init state or isn't running**

1. Check init pod. This will generally tip you to issue if auth, secret or x509 errors exist

```bash
kubectl logs devwebapp -c vault-agent-init
```

2. Verify the vault-tls-secret exists in the default namespace (missing cause x509 in sidecar).

```bash
kubectl get secret
NAME               TYPE                DATA   AGE
vault-tls-secret   kubernetes.io/tls   3      19m
```

3. Read auth policy.

```bash
kubectl exec -i vault-0 -n vault -- vault read auth/kubernetes/role/devwebapp
```

4. Verify vault secret exists.

```bash
kubectl exec -i vault-0 -n vault -- vault kv get secret/devwebapp/config
```

5. Check devwebapp policy.

```bash
kubectl exec -i vault-0 -n vault -- vault policy read devwebapp
```
```text
# Expected output;  Make sure path matches annotation in application manifest.
path "secret/data/devwebapp/config" {
  capabilities = ["read"]
}
```

## Next Steps

You launched Vault in standalone mode with a Helm chart. Learn more about the Vault Helm chart by reading the [documentation](https://developer.hashicorp.com/vault/docs/deploy/kubernetes) or exploring the [project source code](https://github.com/hashicorp/vault-helm).

For more information on Vault in high-availability (HA) mode via the Helm chart, refer to the [high availability documentation](https://developer.hashicorp.com/vault/docs/concepts/ha) or the [Vault Installation to minikube via Helm with Consul tutorial](https://developer.hashicorp.com/vault/tutorials/archive/kubernetes-minikube-consul) for step-by-step instructions.

The pod you deployed used annotations to inject the secret into the file system. Explore how pods can retrieve secrets through the [Vault Injector service via annotations](https://developer.hashicorp.com/vault/tutorials/kubernetes/kubernetes-sidecar), or secrets mounted on [ephemeral volumes](https://developer.hashicorp.com/vault/tutorials/kubernetes-introduction/kubernetes-secret-store-driver).
