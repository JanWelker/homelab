# CloudNativePG

CloudNativePG is one operator in `cnpg-system` and a `Cluster` resource per database, [instead of each chart's bundled PostgreSQL](<https://homelab.wlkr.ch/architecture/decisions/index.md#cloudnativepg-for-every-database-not-the-charts-bundled-one>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `cnpg-system` for the operator; each database in its workload's namespace |
| Depends on | [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) for the database volumes and the backup writers; [cert-manager](<https://homelab.wlkr.ch/platform/cert-manager/index.md>) for the backup plugin's gRPC certificates |
| If it is down | Running databases keep running; failover, upgrades and new clusters stop |
| Health check | `kubectl get clusters.postgresql.cnpg.io -A` → `Cluster in healthy state` |
| Backups | Continuous WAL and a nightly base backup per database, to its own prefix of `offsite` |
| Files | [`payload/platform/cloudnative-pg/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/cloudnative-pg>) |

## Configuration

A `Cluster` is not a StatefulSet with a nicer name:

| It handles | Instead of |
| --- | --- |
| Primary election and failover between instances | A single pod that takes the database down with it |
| `-rw` and `-ro` Services that follow the primary | Hardcoding a pod name and being wrong after a restart |
| Rolling minor-version upgrades, replicas first | A `StatefulSet` image bump and hope |
| A metrics exporter per instance and an upstream Grafana dashboard | No visibility until something is already wrong |

Major-version upgrades are declarative too, but offline: ArgoCD reports Degraded while one runs and the workload is down for its duration. Read [the upstream guide](<https://cloudnative-pg.io/documentation/current/postgres_upgrades/>) before merging one.

Databases claim `rook-ceph-block`, so Ceph's replicas already sit under every database and a single-instance `Cluster` is a defensible default: the data survives a node loss even when the process does not. Where a workload cannot tolerate the restart, more `instances` are the change, as [Authentik](<https://homelab.wlkr.ch/platform/authentik/index.md#database>) and the workloads repository's `advent-wollbi` and `shot-bridge` show.

The operator and the backup plugin each run several replicas, spread per [Replica placement](<https://homelab.wlkr.ch/platform/index.md#replica-placement>), so a Kured drain stalls neither: the operator serves the `Cluster` and `ScheduledBackup` webhooks with `failurePolicy: Fail` and calls the plugin on every `Cluster` reconcile. Leader election keeps one of each reconciling; neither chart ships a PodDisruptionBudget.

### Backups

The [Barman Cloud plugin](<https://cloudnative-pg.io/plugin-barman-cloud/>) runs beside the operator and injects a sidecar into every instance that names an `ObjectStore`. The sidecar archives each WAL segment as PostgreSQL closes it and takes the base backups a `ScheduledBackup` asks for, so a database restores to any second inside the retention window, not just to last night.

| Choice | Why |
| --- | --- |
| The plugin, not `spec.backup.barmanObjectStore` | The in-tree field is deprecated upstream and is removed in a later release |
| One [backup writer](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) per database, in its own namespace | Its keys exist only there and reach only its prefix of `offsite`, so a compromised workload can read or delete its own backups and nobody else's |
| `https://s3.infra.k8s.wlkr.ch`, not the plain RGW Service | Backups hold every row of the database; the Gateway's TLS is the same path Velero uses |
| Base backup nightly, after Velero | The two never contend for the object store; WAL archiving covers the hours between |
| `retentionPolicy` equal to `schedules.ttl` in `payload/platform/velero/application.yaml` | One window to reason about: what Velero can no longer restore, the WAL archive cannot either. Change the two together: each `backup.yaml` restates the value |
| No `encryption` on the store | The plugin offers only server-side encryption (`AES256`, `aws:kms`), which RGW undoes for every key allowed to read the object: it guards the OSDs' disks and nothing else, and needs a KMS beside Ceph. A base backup is therefore as readable as the database, to its own writer and to [`offsite-reader`](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#off-cluster-reader>); the control is who holds those keys and the encrypted dataset the [off-cluster copy](<https://homelab.wlkr.ch/operations/backups/index.md#off-cluster-copy>) lands in. A database whose rows must stay secret from a backup reader encrypts them itself, as the workloads repository's Vaultwarden does with each vault |
| No opting out by omission | The `cnpg-cluster-backed-up` and `cnpg-objectstore-offsite` [admission policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) refuse a `Cluster` without the WAL archiver and a store outside `offsite`; a database rebuilt from elsewhere, like a preview, carries `homelab.wlkr.ch/backup-exempt` with the reason |

`ObjectStore` is a namespaced resource with no cluster-scoped counterpart, so the per-database part is a short, identical stanza (below); everything else is shared: the plugin, and the `cnpg-backups` policy in `payload/platform/security/network-policies/cluster-wide.yaml` that lets any CloudNativePG pod reach the object store.

## Usage

### The contract

**Every workload that needs PostgreSQL gets a CloudNativePG `Cluster`. No chart-bundled database, ever.** A bundled Postgres moves when the application's chart decides — a major version jump inside someone else's patch release; a `Cluster` moves when its `imageName` changes, a Renovate PR with a human in front of it. Most bundled subcharts are also Bitnami's, whose registry terms keep changing. The rule for the [workloads repository](<https://homelab.wlkr.ch/development/add-workload/index.md>):

1. Disable the subchart (`postgresql.enabled: false` or `internalDatabase.enabled: false`) and point the chart at the `Cluster`.
2. Never copy the password. CloudNativePG writes `username`, `password`, `host`, `port`, `dbname` and a ready-made `uri` to `<cluster-name>-app`; charts take those through an `existingSecret` block, and applications without one read `uri` as an environment variable. Nothing goes into Git or OpenBao — nothing outside the cluster ever needs this secret.
3. Put the `Cluster` in the workload's namespace, not `cnpg-system`, so the namespace's `CiliumNetworkPolicy` governs port 5432 and deleting the namespace takes the database with it.
4. Set `enablePDB: false` on a single-instance `Cluster` only. Its `<cluster>-primary` PodDisruptionBudget refuses the eviction, so a node drain hangs on it until [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) gives up. A `Cluster` with replicas keeps the budgets: the operator sees the drain and switches the primary over to a replica in seconds.
5. Set `smartShutdownTimeout: 15`, and on a `Cluster` with replicas `primaryUpdateMethod: switchover`. Every application here holds a pool, so a smart shutdown's wait for open connections only lengthens every restart; after 15 seconds the instance manager shuts down fast and the clients reconnect. The default update method restarts the primary in place on a spec change, leaving no writer for the whole shutdown; a switchover promotes a replica first.
6. Back it up with the [stanza below](<#backing-up-a-database>). Velero's nightly PVC snapshot is crash-consistent and restores only to the night it was taken; the WAL archive restores to any second.
7. Scrape it with its own `PodMonitor`, like Authentik's `podmonitor.yaml`; upstream deprecated `enablePodMonitor`.
8. Run the `minimal` image flavour. `standard` adds pgaudit, pgvector, pg\_failover\_slots and every locale, which nothing here uses and which only add CVEs; contrib extensions such as pg\_trgm ship in both, and any other extension mounts as an [image volume](<https://cloudnative-pg.io/documentation/current/imagevolume_extensions/>).

### Backing up a database

Next to the `Cluster`, in the same namespace, with `<db>` the cluster's name. The S3 user writes `offsite/<namespace>.db/` and nothing else; a second database in the namespace gets a user with its own suffix. The sync wave puts the user and the store ahead of the `Cluster` that names them.

```yaml
---
apiVersion: ceph.rook.io/v1
kind: CephObjectStoreUser
metadata:
  name: <namespace>.db
  namespace: <namespace>
  annotations:
    argocd.argoproj.io/sync-wave: "-2"
spec:
  store: object-store
  clusterNamespace: rook-ceph
  displayName: <namespace> database backups
---
apiVersion: barmancloud.cnpg.io/v1
kind: ObjectStore
metadata:
  name: <db>
  namespace: <namespace>
  annotations:
    argocd.argoproj.io/sync-options: SkipDryRunOnMissingResource=true
    argocd.argoproj.io/sync-wave: "-2"
spec:
  retentionPolicy: 14d   # Velero's schedules.ttl
  configuration:
    destinationPath: s3://offsite/<namespace>.db/
    endpointURL: https://s3.infra.k8s.wlkr.ch
    s3Credentials:
      accessKeyId: {name: rook-ceph-object-user-object-store-<namespace>.db, key: AccessKey}
      secretAccessKey: {name: rook-ceph-object-user-object-store-<namespace>.db, key: SecretKey}
    wal:
      compression: gzip
    data:
      compression: gzip
---
apiVersion: postgresql.cnpg.io/v1
kind: ScheduledBackup
metadata:
  name: <db>
  namespace: <namespace>
spec:
  schedule: "0 0 3 * * *"   # after Velero's daily schedule
  immediate: true
  backupOwnerReference: self
  cluster:
    name: <db>
  method: plugin
  pluginConfiguration:
    name: barman-cloud.cloudnative-pg.io
```

And in the `Cluster`:

```yaml
  plugins:
    - name: barman-cloud.cloudnative-pg.io
      enabled: true
      isWALArchiver: true
      parameters:
        barmanObjectName: <db>
```

`enabled: true` is the webhook's default; written out, ArgoCD's diff matches the live object, since `plugins` is compared as a whole list. Adding the plugin restarts every instance to inject the sidecar: a single-instance database is down for that restart, a replicated one switches over. `immediate: true` takes the first base backup at once, so the WAL archive is restorable from the first day.

## Health check

```bash
kubectl get clusters.postgresql.cnpg.io -A
kubectl cnpg status -n <namespace> <cluster-name>
```

`Cluster in healthy state` is the phrase; ArgoCD's built-in health check reads the same field, which lets a sync wave wait for a database before the application in front of it. The plugin prints the primary, replication lag, WAL position and last failover.

```bash
kubectl get backups.postgresql.cnpg.io -A           # Phase completed, one per night
kubectl get clusters.postgresql.cnpg.io -A \
  -o custom-columns='NS:.metadata.namespace,NAME:.metadata.name,ARCHIVING:.status.conditions[?(@.type=="ContinuousArchiving")].status'
kubectl get objectstores.barmancloud.cnpg.io -A -o yaml | grep -A3 serverRecoveryWindow
```

`ContinuousArchiving` `True` means the last WAL segment reached the object store; `False` means WAL is [piling up](<#pitfalls>). The recovery window lives on the `ObjectStore`, per server name: the `Cluster`'s own backup fields and the `cnpg_collector_*_backup_timestamp` metrics stay empty with a plugin, which upstream documents as deprecated under CNPG-I. `prometheusrule.yaml` therefore reads the `ObjectStore` and `Backup` objects through kube-state-metrics' [custom resource metrics](<https://homelab.wlkr.ch/platform/monitoring/index.md#scrape-targets>): `CNPGBackupStale` when a server's last successful base backup is older than the rule's threshold, `CNPGBackupFailed` when a recent Backup ended in `failed`. WAL archiving is read from the instances' own exporter, whose `pg_stat_archiver` and `archive_status` figures stay accurate under the plugin: `CNPGWALArchivingFailing` when the last attempt failed and none succeeded since, `CNPGWALArchiveBacklog` when segments queue without a failure, a stuck archiver. All four are warnings on the daily mail.

## Pitfalls

- **A stuck archive fills the volume.** PostgreSQL keeps every WAL segment the sidecar has not archived; a broken bucket or policy shows as `ContinuousArchiving` `False` long before the PVC is full. Fix the cause, never delete `pg_wal`.
- **A new database is refused until the next policy run.** Its `<namespace>.db` user gets write access to `offsite` only when the `offsite-policy` CronJob next runs ([Backup writers](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>)); until then archiving fails with `AccessDenied` and PostgreSQL retries, losing nothing.
- **An idle database archives nothing.** A segment is shipped only once it holds WAL, so an empty prefix is not proof the archiver works. Force one, without touching a table: `kubectl -n <namespace> exec <primary-pod> -c postgres -- psql -c "select pg_logical_emit_message(false,'probe','x')" -c "select pg_switch_wal()"`.
- **A dead replica fills the primary.** Its replication slot holds WAL until the replica catches up, so every multi-instance `Cluster` caps it with `max_slot_wal_keep_size` at a quarter of the volume; past that the slot is invalidated and the replica restores from the WAL archive or must be recreated with `kubectl cnpg destroy <cluster> <instance>`.
- **A full volume is not resized by the operator.** An instance stopped with `no free disk space for WALs` keeps its PVC size although `storage.size` grew; patch that PVC to the new size by hand, as [upstream documents](<https://cloudnative-pg.io/documentation/current/instance_manager/>) under "Disk full failure".
- **The operator cannot create host-access pods.** The `controller-pod-limits` [admission policy](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) refuses any pod it creates with host networking, PID, IPC, a `hostPath` or privilege.
- **A restore is a new `Cluster`.** Recovery bootstraps a fresh cluster from the archive; it never rewinds a running one. Give the new cluster its own `ObjectStore` destination, or its archive would mix with the one it was restored from.

## Recovery

### Point-in-time restore

1. Pick the target time (UTC) and check it lies inside the window:

```bash
kubectl -n <namespace> get objectstore <db> -o jsonpath='{.status.serverRecoveryWindow}{"\n"}'
```

1. In the workloads repository, add a second `Cluster` named `<db>-restore` beside the original, which stays untouched: every Application prunes, so a renamed `Cluster` is a deleted one. It bootstraps from the old store, keeping the old name as `serverName`:

```yaml
  bootstrap:
    recovery:
      source: origin
      recoveryTarget:
        targetTime: "2026-10-21 12:00:00+00"
  externalClusters:
    - name: origin
      plugin:
        name: barman-cloud.cloudnative-pg.io
        parameters:
          barmanObjectName: <db>
          serverName: <db>
```

Its own `plugins` entry keeps the same `barmanObjectName` with `serverName: <db>-restore`, so the new archive lands beside the old one.

1. Merge and wait for `Cluster in healthy state`; both databases run, and the application reads the original.
2. In a second PR, point the application at `<db>-restore-app`, rename the `ScheduledBackup` and its `cluster.name` to `<db>-restore`, and delete the original `Cluster`; the sync prunes it.
