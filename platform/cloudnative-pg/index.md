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

The operator and the backup plugin each run several replicas, spread per [Replica placement](<https://homelab.wlkr.ch/platform/index.md#replica-placement>), so a Kured drain stalls neither: the operator serves the `Cluster` and `ScheduledBackup` webhooks with `failurePolicy: Fail` and calls the plugin on every `Cluster` reconcile. Leader election keeps one of each reconciling; neither chart ships a PodDisruptionBudget.

### Backups

The [Barman Cloud plugin](<https://cloudnative-pg.io/plugin-barman-cloud/>) injects a sidecar into instances using an `ObjectStore`. It archives closed WAL segments and takes base backups for `ScheduledBackup`.

| Choice | Why |
| --- | --- |
| The plugin, not `spec.backup.barmanObjectStore` | The in-tree field is deprecated upstream and due for removal |
| One [backup writer](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) per database | Each writes only its own `offsite` prefix. [Protect archived credentials](<https://homelab.wlkr.ch/operations/backups/index.md#off-cluster-copy>) |
| RGW over the HTTPS Gateway | TLS protects database contents in transit |
| Nightly base backups | WAL covers the intervals. Archiving to Ceph keeps a NAS outage from filling database volumes |
| `retentionPolicy` | Follows `schedules.daily` `ttl` in [Velero's `application.yaml`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/velero/application.yaml>), the owner, for one recovery window |
| No `encryption` on the store | RGW decrypts for every authorised reader. Protect writer and reader keys and the [encrypted dataset](<https://homelab.wlkr.ch/operations/backups/index.md#off-cluster-copy>) |
| No opting out by omission | The `cnpg-cluster-backed-up` and `cnpg-objectstore-offsite` [admission policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) refuse a `Cluster` without the WAL archiver and a store outside `offsite`; a database rebuilt from elsewhere, like a preview, carries `homelab.wlkr.ch/backup-exempt` with the reason |

`ObjectStore` has no cluster-scoped counterpart, so each database carries a short, identical stanza (below); the plugin and the `cnpg-backups` policy in `payload/platform/security/network-policies/cluster-wide.yaml`, which lets any CloudNativePG pod reach the object store, are shared.

## Usage

### The contract

**Every PostgreSQL workload gets a CloudNativePG `Cluster`.** Reviewing `imageName` separately keeps database upgrades independent of application charts. In the [workloads repository](<https://homelab.wlkr.ch/development/add-workload/index.md>):

1. Disable the subchart (`postgresql.enabled: false` or `internalDatabase.enabled: false`) and point the chart at the `Cluster`.
2. Consume `<cluster-name>-app` through `existingSecret` or its `uri` as an environment variable. Never copy the password into Git or OpenBao.
3. Put the `Cluster` in the workload's namespace, not `cnpg-system`, so the namespace's `CiliumNetworkPolicy` governs port 5432 and deleting the namespace takes the database with it.
4. Set `enablePDB: false` on a single-instance `Cluster` only. Its `<cluster>-primary` PodDisruptionBudget refuses the eviction, so a node drain hangs on it until [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) gives up. A `Cluster` with replicas keeps the budgets: the operator sees the drain and switches the primary over to a replica in seconds.
5. Set `smartShutdownTimeout: 15`, and on a `Cluster` with replicas `primaryUpdateMethod: switchover`. Every application here holds a pool, so a smart shutdown's wait for open connections only lengthens every restart; after 15 seconds the instance manager shuts down fast and the clients reconnect. The default update method restarts the primary in place on a spec change, leaving no writer for the whole shutdown; a switchover promotes a replica first.
6. [Archive WAL](<#backing-up-a-database>) for point-in-time recovery. Keep every instance PVC in Velero's nightly crash-consistent backup, including replicas. Never set `velero.io/exclude-from-backup` on inherited labels.
7. Scrape it with its own `PodMonitor`, like Authentik's `podmonitor.yaml`; upstream deprecated `enablePodMonitor`.
8. Run the `minimal` image flavour. `standard` adds pgaudit, pgvector, pg\_failover\_slots and every locale, which nothing here uses and which only add CVEs; contrib extensions such as pg\_trgm ship in both, and any other extension mounts as an [image volume](<https://cloudnative-pg.io/documentation/current/imagevolume_extensions/>).

### Backing up a database

Use `<db>` for the `Cluster` name. Give each database its own user and matching prefix. The sync wave creates the user and store before the `Cluster`. Exclude the [generated key](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) from Velero.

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
  secretTemplate:
    labels:
      velero.io/exclude-from-backup: "true"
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
  retentionPolicy: <days>d   # Velero's schedules.daily ttl, in days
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
  schedule: "<six-field cron>"   # after Velero's schedules.daily schedule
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

### NAS volume rehearsal

Match the PostgreSQL major. Choose a completed NAS daily backup [excluding Velero's namespace](<https://homelab.wlkr.ch/platform/velero/index.md#pitfalls>) with `DataUpload` records still present. Delete scratch database files before the nightly schedules.

1. Run separately for `umami` and `advent-wollbi`. The helper selects only database PVCs, checks each download against its upload and requires new volumes. Stop on warnings or ambiguous roles.

   ```bash
   uv run scripts/rehearse-velero.py --context <homelab-context> \
     --database umami --backup <backup>
   ```
2. Require `PostgreSQL scratch recovery OK`. PostgreSQL replays local WAL offline and checks application data. Advent also checks the independent standby, then seeds a fresh replica and verifies streaming over a Unix socket. Operator adoption and application cutover remain untested.
3. Check the namespace label against the printed run and delete only that run.

   ```bash
   kubectl get ns <run> -L homelab.wlkr.ch/velero-rehearsal
   kubectl delete ns <run>
   ```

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
