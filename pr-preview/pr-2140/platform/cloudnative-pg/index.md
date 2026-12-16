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
| Primary election and failover | A single pod that takes the database down with it |
| `-rw` and `-ro` Services that follow the primary | A hardcoded pod name, wrong after a restart |
| Rolling minor-version upgrades, replicas first | A `StatefulSet` image bump and hope |
| A metrics exporter per instance and an upstream Grafana dashboard | No visibility until something is wrong |

Major-version upgrades are declarative but offline: ArgoCD reports Degraded and the workload is down while one runs. Read [the upstream guide](<https://cloudnative-pg.io/documentation/current/postgres_upgrades/>) before merging one.

Databases claim `rook-ceph-block`, so Ceph's replicas already sit under every database and a single-instance `Cluster` is a defensible default: the data survives a node loss even when the process does not. A workload that cannot tolerate the restart gets more `instances`, as [Authentik](<https://homelab.wlkr.ch/platform/authentik/index.md#database>) and the workloads repository's `advent-wollbi` and `shot-bridge` show.

Both controllers use leader election and [replica placement](<https://homelab.wlkr.ch/platform/index.md#replica-placement>).

### Backups

The [Barman Cloud plugin](<https://cloudnative-pg.io/plugin-barman-cloud/>) runs beside the operator and injects a sidecar into every instance that names an `ObjectStore`. The sidecar archives each WAL segment as PostgreSQL closes it and takes the base backups a `ScheduledBackup` asks for, so a database restores to any second inside the retention window.

| Choice | Why |
| --- | --- |
| The plugin, not `spec.backup.barmanObjectStore` | The in-tree field is deprecated upstream and due for removal |
| One [backup writer](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) per database, in its own namespace | Its keys exist only there and reach only its prefix of `offsite` |
| `https://s3.infra.k8s.wlkr.ch`, not the plain RGW Service | Backups hold every row of the database; the Gateway's TLS is the same path Velero uses |
| Base backup nightly, after Velero | The two never contend for the object store; WAL archiving covers the hours between |
| `retentionPolicy` equal to `schedules.ttl` in `payload/platform/velero/application.yaml` | One window: what Velero can no longer restore, the WAL archive cannot either. Change the two together: each `backup.yaml` restates the value |
| No `encryption` on the store | The plugin offers server-side encryption only, which RGW undoes for every key allowed to read: a backup is as readable as its database to its writer and `offsite-reader`. Those keys and the [encrypted dataset](<https://homelab.wlkr.ch/operations/backups/index.md#off-cluster-copy>) are the control |
| No opting out by omission | The `cnpg-cluster-backed-up` and `cnpg-objectstore-offsite` [admission policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) refuse a `Cluster` without the WAL archiver and a store outside `offsite`; a database rebuilt from elsewhere, like a preview, carries `homelab.wlkr.ch/backup-exempt` with the reason |

`ObjectStore` has no cluster-scoped counterpart, so each database carries a short, identical stanza (below); the plugin and the `cnpg-backups` policy in `payload/platform/security/network-policies/cluster-wide.yaml`, which lets any CloudNativePG pod reach the object store, are shared.

## Usage

### The contract

Use a CloudNativePG `Cluster` so PostgreSQL upgrades are reviewed separately from the [workload](<https://homelab.wlkr.ch/development/add-workload/index.md>).

1. Disable the subchart (`postgresql.enabled: false` or `internalDatabase.enabled: false`) and point the chart at the `Cluster`.
2. Never copy the password. CloudNativePG writes `username`, `password`, `host`, `port`, `dbname` and a ready-made `uri` to `<cluster-name>-app`; charts take those through an `existingSecret` block, and applications without one read `uri` as an environment variable. Nothing goes into Git or OpenBao: nothing outside the cluster needs this secret.
3. Put the `Cluster` in the workload's namespace, not `cnpg-system`, so the namespace's `CiliumNetworkPolicy` governs port 5432 and deleting the namespace takes the database with it.
4. Set `enablePDB: false` on a single-instance `Cluster` only. Its `<cluster>-primary` PodDisruptionBudget refuses the eviction, so a node drain hangs on it until [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) gives up. A `Cluster` with replicas keeps the budgets: the operator sees the drain and switches the primary over to a replica in seconds.
5. Set `smartShutdownTimeout: 15`, and on a `Cluster` with replicas `primaryUpdateMethod: switchover`. Every application here holds a pool, so a smart shutdown's wait for open connections only lengthens every restart; after 15 seconds the instance manager shuts down fast and the clients reconnect. The default update method restarts the primary in place on a spec change, leaving no writer for the whole shutdown; a switchover promotes a replica first.
6. Back it up with the [stanza below](<#backing-up-a-database>).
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

Write `enabled: true` to match webhook defaulting. Adding the sidecar restarts instances; `immediate: true` requests the first base backup.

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

## Recovery

### Point-in-time restore

Example: `authentik/authentik-db` → `authentik-db-restore`. For storage loss, [recover the original archive first](<https://homelab.wlkr.ch/operations/backups/index.md#restoring-from-the-copy>) and hold normal reconciliation ([\#2119](<https://github.com/JanWelker/homelab/issues/2119>)).

1. Before bootstrap, sync the namespace's `database` API-egress rule for both exact `cnpg.io/cluster` names (Authentik already lists both). Check operator ingress to TCP 8000, replication and client TCP 5432, scraper TCP 9187, and the shared `cnpg-backups` S3 route. Create a restore writer `authentik.db-restore` and ObjectStore `authentik-db-restore` using the [backup stanza](<#backing-up-a-database>), with its own writer Secret and empty prefix `s3://offsite/authentik.db-restore/`. Wait for the bucket grant; verify source readability and WAL coverage through the target:

```bash
kubectl -n authentik get objectstore authentik-db -o jsonpath='{.status.serverRecoveryWindow}{"\n"}'
```

1. Copy `database.yaml` under a new filename and name the Cluster `authentik-db-restore`. Keep `Prune=false`, the PostgreSQL major and storage settings; update the spread selector. Replace `bootstrap`, add `externalClusters`, and redirect WAL writes via `plugins`:

```yaml
  bootstrap:
    recovery:
      database: authentik
      owner: authentik
      source: origin
      recoveryTarget:
        targetTime: "2026-10-21 12:00:00+00"
  externalClusters:
    - name: origin
      plugin:
        name: barman-cloud.cloudnative-pg.io
        parameters:
          barmanObjectName: authentik-db
          serverName: authentik-db
  plugins:
    - name: barman-cloud.cloudnative-pg.io
      enabled: true
      isWALArchiver: true
      parameters:
        barmanObjectName: authentik-db-restore
```

1. Copy the PodMonitor and ScheduledBackup with unique names and the restored cluster selector and `cluster.name`, respectively. Under enforced policy, check bootstrap and instance API access, healthy status, metrics, and records on both sides of the target (only earlier records should exist). Require completed base backup, new WAL and recoverability of both prefixes before retirement.
2. Quiesce writes; in a separate change update both `authentik-db-rw` and `authentik-db-app` references in the chart values. Test the application, including login. Rehearse rollback by reverting those references while writes remain frozen; after accepting writes, reconcile divergence before switching back.
3. After sign-off, remove the old schedule and protected Cluster manifest and sync. `Prune=false` leaves the old Cluster running. Inventory its PVCs, bound PVs and reclaim policies; set old PVs to `Retain` first if preserving images. Approve explicit deletion of that Cluster, verify which PVCs/PVs remain, then retire only the confirmed old storage. Keep the source ObjectStore, writer and independently verified archive through the recovery window; removing the writer can revoke archive access.
