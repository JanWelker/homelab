---
name: backup-ops
description: Check, run or repair Velero, CloudNativePG WAL and base backups, etcd and OpenBao snapshots, the offsite copy or the TrueNAS pull. Use for backup alerts, missing data, restore readiness and cleanup after workload removal.
---

# Backup operations

Start with `docs/operations/backups.md#backup-chain`. For a status request
or post-merge verification, inspect the latest run after the synced change.
If none has run, report that. Only trigger an on-demand backup when requested;
the operator runs write commands. Confirm the live schedules and avoid
overlap with nightly jobs.

## Source checks

```bash
kubectl -n backup get schedules.velero.io,backups.velero.io,datauploads.velero.io
kubectl get backups.postgresql.cnpg.io,clusters.postgresql.cnpg.io -A
kubectl -n backup get cronjobs,jobs
```

| Source | On demand | Evidence |
| --- | --- | --- |
| Velero | `velero backup create --from-schedule <schedule> -n backup` for the requested scope. Check `velero-daily` and the separate `velero-sessions`. | `Completed`, all expected volumes represented and DataUploads complete. `PartiallyFailed` or a transfer stuck in `Accepted` needs the node-agent logs. |
| CloudNativePG | Create a one-off `Backup` from the database's `ScheduledBackup` spec, keeping its cluster and Barman plugin configuration. | `completed`, `ContinuousArchiving=True`, recent base backup and WAL in the correct prefix. For an idle database see `docs/platform/cloudnative-pg.md#backing-up-a-database`. |
| etcd | `kubectl -n backup create job --from=cronjob/etcd-backup etcd-backup-manual-$(date +%s)` | Snapshot, verification and upload succeeded; new object in `backup-etcd` on TrueNAS. |
| OpenBao | `kubectl -n backup create job --from=cronjob/openbao-snapshot openbao-snapshot-manual-$(date +%s)` | Snapshot and upload succeeded; new object in `backup-openbao` on TrueNAS. |

## End-to-end verification

1. Check the source's result, timestamp and volume coverage. Qualify the API
   group: `kubectl get backup` may return only CloudNativePG objects.
2. For etcd and OpenBao have the operator check the new objects in the
   [NAS buckets](../../../docs/operations/backups.md#nas-buckets), including
   sizes and a ZFS snapshot of each bucket dataset after upload. Old Ceph
   objects provide rollback only. Never request keys.
3. For Velero and PostgreSQL verify object timestamps and sizes per prefix
   using `docs/operations/backups.md#checking-the-reader`. Confirm Cloud Sync
   copied the intended backups and ZFS snapped the copy after the pull.
   Schedules alone do not establish completeness.

## Recovery boundaries

- After a location change, stale `BackupRepository` **objects** can report
  Ready against an empty prefix. Use `docs/platform/velero.md#pitfalls` for
  object recreation. Re-initialising the repositories discards **every**
  Velero backup. It is not a location-change repair.
- Check for a blocked maintenance Job before diagnosing a storage outage.
  If the repository password changed, recover the original value first.
- Workload cleanup requires explicit scope and permission to delete backup
  data. Inventory the database prefix separately from the namespace's Kopia
  data. Use `docs/platform/velero.md#removing-a-deleted-workload` for the latter.

Report one row per source: run, result, object age, off-cluster evidence and
any unverified step. A restore requires its own test.
