# LCI and migration-operator access on VCF 9.0.2

On 1 December 2026, the lab vCenter reported one ready Supervisor and an installed Local Consumption Interface (LCI) Supervisor Service. The checks followed one SSO identity from vCenter into the selected vSphere Namespace and its VKS cluster.

| Scope | Live observation |
|---|---|
| vCenter and LCI | vCenter 9.0.2 build 25148086. The per-cluster Supervisor Services API reported `cci-ns.vmware.com` as `CONFIGURED`, with current and desired versions both `9.0.0+8594cb6b`. The catalog identified it as Local Consumption Interface. |
| vSphere Client | An isolated browser completed normal vCenter SSO. The authenticated Client Plug-ins page returned HTTP 200 and displayed a loading indicator. The test did not verify the LCI row or render the namespace Resources view. |
| Supervisor folder | The SSO domain's built-in `Administrators` group had a direct `SupervisorAdministrator` assignment with propagation enabled. |
| Selected vSphere Namespace | The namespace API returned one explicit `OWNER` entry for a different directory group. The namespace inventory folder had a direct `VM-Service-VM-Management` assignment for SSO `Administrators`. These results came from the namespace API and from direct and inherited vCenter inventory permission queries. |
| Signed-in Supervisor user | A fresh VCF CLI basic SSO login reached Kubernetes `v1.32.9+vmware.2-fips`. A self-subject identity review showed membership in SSO `Administrators` alongside other groups. Reads of the hosting namespace's VKS Cluster objects and PVCs succeeded. |
| Kubernetes grants in the hosting namespace | RoleBindings in the namespace referenced the Kubernetes `edit` and `view` roles for the exact domain-qualified SSO `Administrators` group. Reading only the namespace API's explicit access list would miss these effective grants. |
| Effective Supervisor permissions | Kubernetes self-subject access reviews allowed listing Pods in the hosting namespace, listing Pods across namespaces, and creating `cnsregistervolumes.cns.vmware.com` in the hosting namespace. They denied cluster-wide CRD creation. An actual request to list `vcuiplugins.appplatform.wcp.vmware.com` in the LCI service namespace returned HTTP 403. |
| Inside the VKS cluster | A second VCF CLI login targeted the named guest through the same Supervisor with the same SSO credentials. The selected API server matched the supplied guest kubeconfig and reported Kubernetes `v1.35.5+vmware.1`. A `vmware-system-auth-sync-edit` ClusterRoleBinding granted `cluster-admin` to the exact SSO `Administrators` group. A Pod list in `default` succeeded. Access reviews allowed listing Pods cluster-wide and creating PVs. |

The supplied Supervisor kubeconfig initially returned HTTP 401. Testing used fresh, temporary VCF CLI contexts for the existing lab identity. The workstation verified vCenter against the lab CA and verified the Supervisor using the endpoint certificate returned by that vCenter. The original kubeconfigs were preserved.

Authorization reviews ask Kubernetes whether it would allow the requested operation. The test did not submit a CNS registration or CRD for admission. The observed role bindings identify grants to the group itself. The self-subject access reviews reflect all grants of one identity, which belongs to several groups.
