# Arguments in order: source PVC, source PV, Supervisor PVC/PV, bound VKS PVC/PV.
def binding($cluster; $claim; $volume):
  {clusterUID: $cluster, namespace: $claim.metadata.namespace, pvc: $claim.metadata.name,
   pvcUID: $claim.metadata.uid, pv: $volume.metadata.name, pvUID: $volume.metadata.uid};

. as [$src, $disk, $spvc, $spv, $vpvc, $vpv]
| if length != 6 or $disk.spec.claimRef.uid != $src.metadata.uid or
     $spv.spec.csi.volumeHandle != $disk.spec.csi.volumeHandle or
     $vpv.spec.csi.volumeHandle != $spvc.metadata.name or
     $vpvc.metadata.name != $src.metadata.name
  then error("expected six matching evidence objects from a completed adoption") else . end
| {
    apiVersion: "migration.vks.example/v1alpha1", kind: "FCDHandoff",
    metadata: {name: $name, namespace: $spvc.metadata.namespace},
    spec: {
      sourceNamespace: $src.metadata.namespace, deployment: $deployment, backupName: $backup,
      fcdID: $disk.spec.csi.volumeHandle, capacity: $disk.spec.capacity.storage,
      filesystem: ($disk.spec.csi.fsType | if . == null or . == "" then $vpv.spec.csi.fsType else . end),
      supervisor: binding($supervisorUID; $spvc; $spv),
      destination: binding($vksUID; $vpvc; $vpv)
    }
  }
