# Rook-Ceph

Distributed block storage using [Rook](<https://rook.io/>) as the Kubernetes operator for [Ceph](<https://ceph.io/>), the component that still has your data after a node dies; [why Ceph](<https://homelab.wlkr.ch/architecture/decisions/index.md#rook-ceph-not-longhorn-or-local-volumes>). Never ignore a `WARN`.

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

Each worker has a raw partition labelled `rook-osd`, created by Ignition as the **last** partition with whatever the root leaves, which Rook adds as an OSD; block data is replicated across them. `placement.all` leaves the control-plane taint untolerated, so no Ceph daemon runs beside etcd: their fsyncs on one disk stall each other. Its contents are wherever Ceph last wrote them, so inserting a partition ahead of it shifts its offset and takes the OSD data with it: changing the partition table is a [reinstall](<https://homelab.wlkr.ch/operations/nodes/index.md>), not an edit.

Ignition declares it with `format: none` and `wipe_filesystem: true`, because `ceph-volume` reads the BlueStore *signature*, not the partition table, and a reinstalled node would present an OSD from a cluster that no longer exists. Ceph declines any device that already carries a filesystem; see [No OSDs after reprovisioning](<#no-osds-after-reprovisioning>).

### Storage classes

| StorageClass | Provides | Notes |
| --- | --- | --- |
| `rook-ceph-block` | RBD block volumes, cluster default | `ReadWriteOnce` only; `ReadWriteMany` needs CephFS. Pruning a PVC deletes its volume; see [Backups](<https://homelab.wlkr.ch/operations/backups/index.md>) |
| `ceph-bucket` | S3 buckets | `Retain` preserves data. Deleting the owner's claim can [revoke owner and writer access](<https://github.com/rook/rook/blob/bc13753df71b0667c2a2afa511e2d07c0ead3b69/pkg/operator/ceph/object/bucket/provisioner.go#L343-L363>) |

### Object storage

A `CephObjectStore` provides an S3 endpoint at `http://rook-ceph-rgw-object-store.rook-ceph.svc`, so backups and log chunks live somewhere other than the block pool they protect. The infra Gateway publishes the same endpoint as `https://s3.infra.k8s.wlkr.ch` for [Velero](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>), whose S3 client only signs cleanly over TLS. More than one RGW instance (`gateway.instances`) keeps a node reboot from stalling a backup, which only holds on separate nodes: `gateway.placement` carries the spread constraint, because `placement.all` belongs to the `CephCluster` and never reaches this CR. It is a hard one: every gateway is daemon `a`, so on one node Prometheus drops their counters, and the descheduler never evicts a `system-cluster-critical` pod to fix that. The data pool is erasure coded (`dataChunks` and `codingChunks`): less overhead than three replicas, safe at `failureDomain: host` only with more workers than chunks.

### Off-cluster reader

`offsite-reader` owns `offsite` even with [Cloud Sync](<https://homelab.wlkr.ch/operations/backups/index.md#off-cluster-copy>) disabled. Keep its generated key. Rook can publish empty credentials with `spec.keys`; changing the user alone leaves the claim's Secret stale.

| Setting | Why |
| --- | --- |
| `CephObjectStoreUser` in `rook-ceph/offsite-reader.yaml` | Rehearse rotation in isolation. Require matching nonempty user and claim Secrets, old-key rejection and a successful policy change. An unchanged `offsite-policy` run skips S3 |
| `bucketOwner: offsite-reader` on `backup/offsite-bucket` | TrueNAS lists buckets owned by its S3 user. Keep the owner and claim together |
| Full `opMask` | Rook creates an owned bucket and sets its policy with the owner's own keys |
| `obcAllowAdditionalConfigFields` in `rook-ceph-operator/kustomization.yaml` | Enables `bucketPolicy` and `bucketOwner`. [Admission](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) restricts owner selection to this claim because it receives the owner's keys |

### Backup writers

Each `CephObjectStoreUser` writer has a prefix `offsite/<user>/`. Keep the etcd and OpenBao users for [rollback](<https://homelab.wlkr.ch/operations/backups/index.md#nas-buckets>).

| Setting | Why |
| --- | --- |
| `allowUsersInNamespaces: ["*"]` in `rook-ceph-cluster/application.yaml` | With `spec.clusterNamespace: rook-ceph`, Rook writes `rook-ceph-object-user-object-store-<user>` beside the user (`AccessKey`, `SecretKey`, `Endpoint`) |
| `spec.secretTemplate.labels` | Rook labels the owner's and database writers' Secrets `velero.io/exclude-from-backup=true`. On recovery let Rook reconcile them from the users. The `backup` namespace is [excluded](<https://homelab.wlkr.ch/operations/backups/index.md#velero>) |
| Named `<namespace>.<purpose>` | Rook gives a CR an existing user's keys if their names match. Namespace names cannot contain dots, so the [admission policy](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) enforces a unique prefix outside `rook-ceph` |
| `offsite-policy` CronJob in `backup/offsite-policy.yaml` | Generates the claim's `bucketPolicy` from existing users because Ceph lacks `${aws:username}`. Argo CD ignores that field (`backup/application.yaml`) |
| Bucket-wide listing | S3 clients check the bucket first. Writers can list all names but read and change objects only in their own prefix |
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

The operator chart's ceph-csi-operator subchart deploys the RBD driver only once an `OperatorConfig` and a `Driver` CR tell it what to run; without them every PVC stays `Pending` on `ExternalProvisioning`. Rook's `ceph-csi-drivers` chart ships them, but its nodeplugin ClusterRole cannot drop the grants step 4 below cuts, so they live in `csi-driver.yaml`.

| Setting | Why |
| --- | --- |
| `csi-driver.yaml` in `rook-ceph`, with `SkipDryRunOnMissingResource` | The CRs need the ceph-csi-operator's CRDs, which arrive with the operator chart |
| `OperatorConfig` pointing at the chart's image-set `ConfigMap` | A chart bump moves every sidecar and the cephcsi image together |
| Driver name `rook-ceph.rbd.csi.ceph.com` | Derived from the namespace and must match the StorageClasses' `provisioner`. RBD is the only driver; CephFS is not enabled |
| More than one controller plugin replica, `RollingUpdate` without surge, a PodDisruptionBudget | A drain of the provisioner's node otherwise stalls every provision, attach, resize and snapshot until the pod reschedules. The operator already keeps the replicas on distinct nodes with required anti-affinity and runs every sidecar with leader election, so the `Driver` CR carries no spread constraint, and no field for one |
| `csi-rbac.yaml` | The ceph-csi-operator creates no ServiceAccounts, and `CSI_SERVICE_ACCOUNT_PREFIX` fixes their names. Without them the Deployment and DaemonSet create no pods |
| `$patch: delete` in `rook-ceph-operator/kustomization.yaml` | The subchart's `NetworkPolicy` allows every egress, and no value turns it off ([why that matters](<https://homelab.wlkr.ch/platform/security-policies/index.md#network-policies>)); the one the operator creates for the controller plugin stays |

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

### cephx keys stay on aes

Keep CSI on `aes` until every worker supports the new key type: krbd can reject every new map while existing mounts and Ceph health look fine. Keep both ciphers allowed and monitor key fetches enabled for restarting OSDs.

1. Follow [Rook's rotation guide](<https://rook.io/docs/rook/latest-release/Storage-Configuration/Advanced/cephx-key-rotation/>). Rotate daemons separately; an explicit daemon type enables emergency ciphers. Reverting a generation cannot restore keys.
2. At each [maintenance checkpoint](<https://github.com/JanWelker/homelab/issues/2217>), save fresh JSON from `kubectl -n rook-ceph get cephcluster rook-ceph -o json`, `ceph status -f json` and `ceph mon dump -f json` in that order:

   ```bash
   jq -es --arg stage before -f scripts/cephx-check.jq cluster.json status.json mon.json
   ```
3. Repeat with `rotated` after ticket expiry and `unmuted` after restoring alerts. Inspect sticky mutes directly. Test fresh mounts and cross-node remounts at each step; stop on any failure.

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

See [Authentik's claim](<https://github.com/JanWelker/homelab/blob/main/payload/platform/authentik/backup.yaml>). The [apps project](<https://homelab.wlkr.ch/platform/argocd/index.md#projects>) cannot submit claims yet. Recreating a claim changes its [generated RGW user](<https://github.com/rook/rook/blob/bc13753df71b0667c2a2afa511e2d07c0ead3b69/pkg/operator/ceph/object/bucket/rgw-handlers.go#L118-L125>).

1. Run `radosgw-admin bucket list` with `--rgw-realm`, `--rgw-zonegroup` and `--rgw-zone` from the gateway's arguments. Require `loki` and `offsite`. Check `<namespace>-db` in RGW, `obc-<namespace>-db-archive` (`ObjectBucket`) and `db-archive` (claim, ConfigMap and Secret) are free. Rook replaces both generated objects on reconciliation.
2. Require `Bound`, matching `BUCKET_NAME` and the [Velero exclusion](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) on the owned Secret after creation and updates. Keep the claim in Velero.
3. Before switching Barman, verify emptiness, upload, readback, deletion and cross-bucket denials with `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. Keep [existing writers](<#backup-writers>) through archive expiry.

### Quotas

RGW checks the bucket owner's `spec.quotas.maxSize`, so writer quotas cannot isolate `offsite` prefixes. A claim's `additionalConfig.maxSize` limits its generated user; Rook skips it with `bucketOwner`. A bucket cap needs `bucketMaxSize` enabled in the operator allowlist and tested in RGW.

Record per-prefix peaks through retention, WAL bursts and restore overlap. Compare `radosgw-admin bucket stats --bucket offsite` and `ceph df detail` with recovery demand. Keep [admission](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) advisory until limits leave recovery headroom and backups, pulls and restores succeed.

### Dashboard login

After Authentik (`infra-users`), log in as `admin`. Rook restores `rook-ceph-dashboard-password` on restart; create a second user for a custom password.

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

### No OSDs after reprovisioning

A node whose `rook-osd` partition still carries a previous cluster's BlueStore signature gets no OSD: the `CephCluster` reports `Ready` with `HEALTH_WARN`, `kubectl -n rook-ceph get pods -l app=rook-ceph-osd` is empty, and the first PVC — `data-openbao-0` on a fresh bootstrap — stays `Pending`.

> [!CAUTION]
>
> **The old cluster's data is already gone**
>
> Once the mons that held the cluster map left with the old control plane, those OSDs cannot be re-adopted by anything. Take a backup off the disks *before* a rebuild if you need one.

1. Confirm the cause:

   ```bash
   kubectl -n rook-ceph logs job/rook-ceph-osd-prepare-<node> | tail -3
   # skipping device "nvme0n1p10" because it contains a filesystem "ceph_bluestore"
   # skipping osd.3: "..." belonging to a different ceph cluster "..."
   ```
2. Rebuild the node, steps 3 to 7 of [Rebuilding or repartitioning a node](<https://homelab.wlkr.ch/operations/nodes/index.md#rebuilding-or-repartitioning-a-node>): `make reinstall` only arms the PXE menu, and the [installer](<https://homelab.wlkr.ch/architecture/boot-process/index.md>) wipes the disk when the node network-boots.
3. If the node cannot be rebuilt now, wipe the partition by hand over SSH. `wipefs` removes the signature Rook skips on; the `dd` removes the BlueStore label behind it. Address it by label, as Ignition does, rather than by the device name in the log:

   ```bash
   sudo wipefs -a /dev/disk/by-partlabel/rook-osd
   sudo dd if=/dev/zero of=/dev/disk/by-partlabel/rook-osd bs=1M count=200
   ```
4. Restart the operator so it recreates the `osd-prepare` jobs:

   ```bash
   kubectl -n rook-ceph rollout restart deploy/rook-ceph-operator
   ```
5. Confirm an OSD per node and a binding PVC:

   ```bash
   make storage-check
   ```
