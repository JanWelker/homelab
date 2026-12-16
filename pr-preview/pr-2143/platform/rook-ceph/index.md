# Rook-Ceph

[Rook](<https://rook.io/>) runs [Ceph](<https://ceph.io/>) for [replicated storage](<https://homelab.wlkr.ch/architecture/decisions/index.md#rook-ceph-not-longhorn-or-local-volumes>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `rook-ceph` |
| Depends on | A raw `rook-osd` partition on every worker, written at install time |
| If it is down | Every pod with a volume — `openbao` first, which turns a storage problem into a cluster problem |
| Health check | `make storage-check` — it binds a real PVC, which `ceph status` alone does not prove |
| UI | `rook.infra.k8s.wlkr.ch` |
| Files | [`payload/platform/rook-ceph-operator/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/rook-ceph-operator>): the operator's `rook-ceph` chart, in `kustomization.yaml`. [`payload/platform/rook-ceph-cluster/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/rook-ceph-cluster>): the `rook-ceph-cluster` chart, whose `valuesObject` holds the `CephCluster`, the object store and the storage classes. [`payload/platform/rook-ceph/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/rook-ceph>): the CSI driver and its RBAC, the dashboards and the UI route |

## Configuration

### Disks

Each worker has a raw `rook-osd` partition. Moving its offset destroys access to the OSD data. `placement.all` keeps monitors and OSDs off control-plane disks to avoid competing with etcd's fsyncs. Ignition wipes filesystem signatures on reinstall; Ceph skips devices with stale BlueStore labels. See [No OSDs after reprovisioning](<#no-osds-after-reprovisioning>).

### Storage classes

| StorageClass | Provides | Notes |
| --- | --- | --- |
| `rook-ceph-block` | RBD block volumes, cluster default | `ReadWriteOnce` only; `ReadWriteMany` needs CephFS, which is not enabled. Block PVs are deleted with their claim, and every Application prunes, so removing a PVC from Git removes the volume — see [Backups](<https://homelab.wlkr.ch/operations/backups/index.md>) |
| `ceph-bucket` | S3 buckets from the object store | Reclaim `Retain`, so deleting a claim cannot delete the bucket |

### Object storage

The infra Gateway serves RGW as `https://s3.infra.k8s.wlkr.ch` for [Velero](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>). The store's own `gateway.placement` spreads RGW instances across nodes so a reboot cannot stall backups. The erasure-coded data pool needs more workers than chunks for redundancy.

### Off-cluster reader

TrueNAS pulls the [off-cluster copy](<https://homelab.wlkr.ch/operations/backups/index.md#off-cluster-copy>) as one S3 user, `offsite-reader`, which owns the `offsite` bucket every backup writes into, so TrueNAS sees that bucket in its list.

| Setting | Why |
| --- | --- |
| `CephObjectStoreUser` in `rook-ceph/offsite-reader.yaml` | One key pair for the pull, in the Secret `rook-ceph-object-user-object-store-offsite-reader` and, through `bucketOwner`, in the `offsite-bucket` claim's Secret |
| `bucketOwner: offsite-reader` on `backup/offsite-bucket` | S3 lists only the buckets a user owns, and TrueNAS's Cloud Sync form picks the bucket from that list. A bucket has exactly one owner |
| Full `opMask` | Rook creates an owned bucket and sets its policy with the owner's own keys |
| `obcAllowAdditionalConfigFields` in `rook-ceph-operator/kustomization.yaml` | Rook ignores `bucketPolicy` and `bucketOwner` unless listed. `bucketOwner` hands a claim the keys of the user it names, so the `obc-bucket-owner` [admission policy](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) allows it on that one claim only |

### Backup writers

Each backup writes into the `offsite` bucket as its own S3 user, declared as a `CephObjectStoreUser` next to the job or database it belongs to, under the prefix `offsite/<user>/`. Adding a user is all it takes; nothing lists the writers by hand.

| Setting | Why |
| --- | --- |
| `allowUsersInNamespaces: ["*"]` on the store in `rook-ceph-cluster/application.yaml` | A user may live in any namespace, with `spec.clusterNamespace: rook-ceph`; Rook writes its keys to the Secret `rook-ceph-object-user-object-store-<user>` beside it (`AccessKey`, `SecretKey`, `Endpoint`) |
| Named `<namespace>.<purpose>` | The S3 user ID is the CR's name, one ID space for the whole cluster, and Rook hands a CR the keys of an existing user with that ID. A namespace name cannot contain a dot, so the prefix before it names exactly one namespace; the `object-store-user-scope` [admission policy](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) enforces it outside `rook-ceph` |
| `offsite-policy` CronJob in `backup/offsite-policy.yaml` | Every few minutes, writes the `offsite` claim's `bucketPolicy` from the users that exist: each may list the bucket and do anything under its own prefix. Ceph's bucket policies have no `${aws:username}` variable, so the policy is generated. Argo CD ignores the field, see `backup/application.yaml` |
| Listing is not per prefix | The S3 clients check the bucket before they touch their prefix, so every writer can list the object names of the others; it can read or change none of them |
| `offsite-reader` may get every object | An object belongs to the user that wrote it, not to the bucket's owner |

### Monitoring

In `rook-ceph-cluster/application.yaml`'s `valuesObject`:

| Setting | Why |
| --- | --- |
| `monitoring.enabled` | Turns on the mgr `prometheus` module and lets the operator maintain a `ServiceMonitor`. Without it a degraded pool, a down OSD or a near-full cluster is invisible to Prometheus, and a full Ceph cluster stops accepting writes |
| `monitoring.createPrometheusRules` | Ships Ceph's own alerting rules as a `PrometheusRule`. Its CRD comes from the `prometheus-operator-crds` Application; a sync before it lands fails and is retried — see [Monitoring](<https://homelab.wlkr.ch/platform/monitoring/index.md#crds>) |
| `monitoring.prometheusRuleOverrides` | `CephOSDDownHigh` gets a `for:` because upstream fires it, as critical, on the first evaluation with one OSD of a small cluster down, which a Rook upgrade's rolling OSD restart always is; an OSD that stays down still pages after it. `CephNodeDiskspaceWarning` and, under `cephConfig`, `mon_data_avail_warn` are lowered to the kubelet's image garbage-collection threshold: the mon store shares the root filesystem with the images, which the kubelet only prunes there |
| `cephClusterSpec.dashboard.prometheusEndpoint` | The dashboard's Prometheus link. The operator owns `mgr/dashboard/PROMETHEUS_API_HOST` and writes it from this field whenever it restarts the dashboard module, so the same key under `cephConfig` is blanked at the next operator restart |
| `cephClusterSpec.cephConfig` `mgr/dashboard/GRAFANA_*` | The Grafana link, through the mon config store, which the operator reapplies on every reconcile, rather than a one-off `ceph dashboard set-*` Job; the operator has no field for it |
| `mon_cluster_log_level: info` | The mons copy the cluster log to stderr, and at the `debug` default Rook's probes and the mgr's pgmap ticks flood [Loki](<https://homelab.wlkr.ch/platform/logging/index.md>). Warnings and errors are unaffected |

Rook's Grafana dashboards are vendored in `grafana-dashboards.yaml` — see [Monitoring → Dashboards](<https://homelab.wlkr.ch/platform/monitoring/index.md#dashboards>).

### CSI driver

The ceph-csi-operator deploys RBD once an `OperatorConfig` and `Driver` exist; otherwise PVCs stay `Pending` on `ExternalProvisioning`. We use `csi-driver.yaml` because the `ceph-csi-drivers` chart cannot omit the nodeplugin grants cut below.

| Setting | Why |
| --- | --- |
| `csi-driver.yaml` in `rook-ceph`, with `SkipDryRunOnMissingResource` | The CRs need the ceph-csi-operator's CRDs, which arrive with the operator chart |
| `OperatorConfig` pointing at the chart's image-set `ConfigMap` | A chart bump moves every sidecar and the cephcsi image together |
| Driver name `rook-ceph.rbd.csi.ceph.com` | Derived from the namespace and must match the StorageClasses' `provisioner`. RBD is the only driver; CephFS is not enabled |
| More than one controller plugin replica, `RollingUpdate` without surge, a PodDisruptionBudget | A drain of the provisioner's node otherwise stalls every provision, attach, resize and snapshot until the pod reschedules. The operator already keeps the replicas on distinct nodes with required anti-affinity and runs every sidecar with leader election, so the `Driver` CR carries no spread constraint, and no field for one |
| `csi-rbac.yaml` | The ceph-csi-operator creates no ServiceAccounts, and `CSI_SERVICE_ACCOUNT_PREFIX` fixes their names. Without them the Deployment and DaemonSet create no pods |
| `$patch: delete` in `rook-ceph-operator/kustomization.yaml` | Removes the chart's allow-all policy. The controller plugin's is generated at runtime; the operator only skips it with host networking, which bypasses pod policy. See [\#1849](<https://github.com/JanWelker/homelab/issues/1849>). |

> [!WARNING]
>
> **`csi` values on the operator chart do nothing**
>
> Helm accepts values a chart no longer reads. Driver settings go in `csi-driver.yaml`.

`csi-rbac.yaml` is the RBD half of the ceph-csi-operator's `deploy/multifile/csi-rbac.yaml` at the version the rook-ceph chart pulls in; Renovate does not see it. To refresh it:

1. Fetch and rename:

   ```bash
   curl -sSfL https://raw.githubusercontent.com/ceph/ceph-csi-operator/vX.Y.Z/deploy/multifile/csi-rbac.yaml \
     | sed -e 's/ceph-csi-operator-system/rook-ceph/' -e 's/ceph-csi-operator-//'
   ```
2. Keep only the rbd documents (CephFS, NFS and NVMe-oF are not enabled).
3. Re-indent the sequences for yamllint and prefix the cluster-scoped names.
4. Drop `secrets`, `serviceaccounts` and `serviceaccounts/token` from both plugin ClusterRoles. Only KMS integrations need those grants. Keep named Secret reads in the namespace Roles: the provisioner for both plugins, the node key only for the node plugin.
5. Drop controller grants for CSI add-ons, group snapshots, replication and snapshot metadata (including its TokenReview and SubjectAccessReview). The driver explicitly uses single-volume snapshots.
6. On disposable storage, verify write/read, expansion, a snapshot, restoration to a second PVC, and deletion of the snapshot and both volumes.

### cephx keys stay on aes

Ceph 20 warns about the legacy `aes` cipher, and every key here is deliberately on it: the kernel client krbd does not implement `aes256k`, so CSI keys moved to it make every `rbd map` fail with `map failed: (22) Invalid argument` while Ceph reports the rotation a success. Two ciphers in one cluster trigger `AUTH_EMERGENCY_CIPHERS_SET` and buy no security. In `rook-ceph-cluster/application.yaml`'s `valuesObject`:

| Setting | Why |
| --- | --- |
| `keyType: aes` | krbd cannot use anything else |
| `mon_auth_allow_insecure_key: "true"` | Its default differs between mons; one that says `false` refuses an OSD's start-up key fetch, and an OSD whose on-disk key predates a rotation then fails with `Permission denied` |
| `keyRotationPolicy: KeyGeneration` | Changing `keyType` alone never rotates existing keys while the policy is `Disabled` |
| `keyGeneration` | Rotation only triggers on an increase, so a generation can never be lowered to undo one |
| `healthCheck.muteHealthWarning` | The `AUTH_*` warnings would otherwise keep the Application `Degraded` while the data is healthy. Temporary: remove once RBD moves to the userspace `rbd-nbd` mounter and the keys can leave `aes` |

### SELinux

`hostpathRequiresPrivileged` in `rook-ceph-operator/kustomization.yaml` runs every Ceph daemon privileged: `container_t` may not write their hostPath data or use another pod's admin socket. The cost is in [Limitations](<https://homelab.wlkr.ch/architecture/limitations/index.md>).

## Usage

### Requesting a volume

Any workload can claim the default class:

```yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: my-app-data
  namespace: my-app
spec:
  accessModes:
    - ReadWriteOnce
  resources:
    requests:
      storage: 5Gi
```

Add `storageClassName: rook-ceph-block` to say so explicitly. A Deployment with two replicas sharing one RWO PVC schedules one pod and leaves the other in `ContainerCreating` with a multi-attach error.

### Requesting a bucket

Ask for an `ObjectBucketClaim`; Rook creates the bucket and writes a `ConfigMap` (`BUCKET_NAME`, `BUCKET_HOST`, `BUCKET_PORT`) and a `Secret` (`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`) sharing the claim's name:

```yaml
apiVersion: objectbucket.io/v1alpha1
kind: ObjectBucketClaim
metadata:
  name: my-app-bucket
  namespace: my-app
spec:
  generateBucketName: my-app
  storageClassName: ceph-bucket
```

No claim is copied off the cluster, so the `obc-backup-exempt` [admission policy](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) refuses one without the annotation `homelab.wlkr.ch/backup-exempt` and its reason, as Loki's carries. A backup does not get a bucket: it is a [backup writer](<#backup-writers>) in `offsite`.

### Quotas

A full object store stops every writer, so the `object-store-quota` [policy](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) asks a new user outside `rook-ceph` for `spec.quotas.maxSize` and a new claim for `maxSize` in `additionalConfig`. It only warns until every object carries one.

### Dashboard login

The dashboard sits behind Authentik for `infra-users`, then asks for its own login. The only user is `admin`, and its password is the `rook-ceph-dashboard-password` Secret, which the operator writes back to Ceph whenever it restarts, undoing a password changed in the dashboard. For a password of your own, add a second user rather than changing `admin`.

```bash
kubectl -n rook-ceph get secret rook-ceph-dashboard-password -o jsonpath='{.data.password}' | base64 -d; echo
```

## Health check

### Is storage ready?

```bash
make storage-check
```

Run it after the GitOps handover: a `CephCluster` reports `Ready` with no OSDs. It stops at the first missing link:

| Check | What its absence means |
| --- | --- |
| `CephCluster` is `Ready` | the cluster Application has not synced yet |
| an OSD pod is `Running` | Rook took no disk — see [No OSDs after reprovisioning](<#no-osds-after-reprovisioning>) |
| `ceph health` is not `HEALTH_ERR` | Ceph itself is unwell; `HEALTH_WARN` is allowed through |
| the CSI driver is registered | no `Driver` CR, so the ceph-csi-operator deployed nothing |
| node plugin and provisioner are up | usually a ServiceAccount the DaemonSet cannot find |
| a 1 GiB PVC binds and is cleaned up | the only check that proves the other five |

The PVC check waits `TIMEOUT` seconds (default in `scripts/storage-check.sh`); `NAMESPACE` and `CLASS` override where and what it asks for.

Ceph's own view, from the script's toolbox: `HEALTH_OK`, every OSD `up` and `in`:

```bash
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph status
```

## Pitfalls

> [!WARNING]
>
> **Ceph warnings show as Degraded**
>
> ArgoCD maps `HEALTH_WARN` to Degraded, so `rook-ceph-cluster` reports Degraded for the whole of a warning; nothing else waits on it — see [GitOps](<https://homelab.wlkr.ch/architecture/gitops/index.md>).

> [!WARNING]
>
> **Rook skips tainted nodes**
>
> The operator neither creates nor updates an OSD on a node with a taint `placement.all` does not tolerate, `PreferNoSchedule` included, and logs `placement settings do not match`. [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) taints every node waiting for its reboot lock, so that taint is tolerated.

## Recovery

### Choosing a recovery path

| Failure | First action |
| --- | --- |
| etcd quorum lost, control-plane disks intact | Preserve member data and PKI; follow [etcd restore](<https://homelab.wlkr.ch/operations/backups/index.md#etcd-restore>) once quorum cannot be recovered. |
| Control-plane disks lost, Ceph workers survive | [Preserve and assess the workers](<#surviving-workers>); restore the original Kubernetes identity if possible. |
| One OSD lost, other OSDs and mons healthy | Check PG availability and remaining redundancy; follow [Rook's OSD replacement](<https://rook.io/docs/rook/latest/Storage-Configuration/Advanced/ceph-osd-mgmt/>). Never purge until Ceph reports that OSD safe to destroy. |
| Ceph storage confirmed lost | Recover from the [off-cluster copy](<https://homelab.wlkr.ch/operations/backups/index.md#restoring-from-the-copy>); hold consumers and backup writers until data is validated ([\#2119](<https://github.com/JanWelker/homelab/issues/2119>)). |
| Site lost | Establish which independent copy is actually reachable; the local NAS is [not off-site](<https://homelab.wlkr.ch/architecture/limitations/index.md>). Restore onto new storage if a usable copy exists. |

### Surviving workers

1. Fence old controllers and keep normal GitOps suspended. Before PXE, fresh Rook reconciliation or disk changes, inventory worker monitor stores under `dataDirHostPath`, OSD devices by serial and BlueStore identity, and the original Ceph FSID. Compare views from survivors and saved maps; preserve disk images and monitor state before repair.
2. Verify the matching etcd snapshot, host PKI (including CA and service account keys), API encryption configuration and keys if used, Rook metadata/keyrings, and an independent, readable backup copy. If identity, monitor state, OSD coverage or recovery material is uncertain, stop and retain the originals. A snapshot alone cannot restore the control-plane files.
3. Prefer the original API and etcd identity with its Rook and PV/PVC metadata. If that is unavailable, evaluate [Rook adoption](<https://rook.io/docs/rook/latest/Troubleshooting/disaster-recovery/#adopt-an-existing-rook-ceph-cluster-into-a-new-kubernetes-cluster>) on isolated copies only, with a usable monitor store and sufficient OSDs; recovering Ceph alone does not recover the Kubernetes bindings.
4. Rehearse separately from a clean rebuild: seed a file and save its hash and PV handle; lose only the control plane in an isolated copy. Verify original FSID, monitor quorum, OSD/PG health, and mount that existing volume read-only to compare its hash before enabling consumers. If evidence fails, preserve disks and test restoration onto new storage.

### No OSDs after reprovisioning

A stale BlueStore signature can block provisioning on a confirmed clean rebuild. A different FSID is evidence of an older cluster, not permission to erase it.

1. Inspect `job/rook-ceph-osd-prepare-<node>` logs for device and FSID.
2. Once the [assessment](<#surviving-workers>) rules out reuse, obtain explicit approval for the identified disk and follow [node reprovisioning](<https://homelab.wlkr.ch/operations/nodes/index.md#rebuilding-or-repartitioning-a-node>).
3. Confirm the replacement OSD and a binding PVC:

   ```bash
   make storage-check
   ```
