---
name: backup-ops
description: Check, run or repair Velero, CloudNativePG, etcd and OpenBao backups. Use for backup alerts, migrations, archive exclusions, NAS outage tests, TrueNAS Cloud Sync shutdown, credential retirement or rollback, restore rehearsals and workload cleanup.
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
2. Verify both Velero schedules use `nas`, daily excludes `backup` and every
   database PVC transferred. If DataUploads are unreadable, match controller
   submissions to node-agent completions by backup, transfer and `namespace/PVC`.
3. Check daily Secret names using the `velero` container's `Backing up item`
   records for that backup and `resource=secrets`. `Processing item` includes
   skipped objects. Use Loki for rotated logs. Have the operator verify
   [archive member names](../../../docs/operations/backups.md#velero) independently.
   Never request keys or extract Secret data.
4. Check object sizes and a common recursive snapshot of all three
   [NAS buckets](../../../docs/operations/backups.md#nas-buckets) after upload.
   Distinguish live restores from restores using only the snapshot.
5. Check PostgreSQL archives in Ceph. For [Cloud Sync shutdown or rollback](../../../docs/operations/backups.md#cloud-sync-shutdown),
   verify task state, credential references and Ceph access separately.

## Recovery boundaries

- Preserve both locations, repositories and their password through garbage collection.
  Test `nas` with `docs/platform/velero.md#usage`. Never re-initialise
  repositories during a migration; see `docs/platform/velero.md#pitfalls`.
- Check for a blocked maintenance Job before diagnosing a storage outage.
  If the repository password changed, recover the original value first.
- For a planned S3 interruption, agree a restart deadline, avoid active jobs
  and check the location alert fires and clears while Ceph and WAL stay healthy.
- Workload cleanup requires explicit scope and permission to delete backup
  data. Inventory the database prefix separately from the namespace's Kopia
  data. Use `docs/platform/velero.md#removing-a-deleted-workload` for the latter.

Report one row per source: run, result, object age, off-cluster evidence and
any unverified step. A restore requires its own test.
