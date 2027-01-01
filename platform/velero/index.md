# Velero

[Velero](<https://velero.io/>) backs up objects and PVCs nightly to [TrueNAS](<https://homelab.wlkr.ch/operations/backups/index.md#nas-buckets>). See [coverage and restores](<https://homelab.wlkr.ch/operations/backups/index.md>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `backup` |
| Depends on | TrueNAS, OpenBao and [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) |
| If it is down | Nightly backups stop; `VeleroBackupTooOld` fires |
| Health check | `kubectl -n backup get backupstoragelocation` reads `Available` |
| Files | [`payload/platform/velero/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/velero>), [`payload/platform/backup/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/backup>), [`payload/platform/snapshot-controller/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/snapshot-controller>) |

## Configuration

In `application.yaml`'s `valuesObject` unless a file is named:

| Setting | Why |
| --- | --- |
| Ceph `checksumAlgorithm` and HTTPS Gateway | RGW rejects trailing checksums and, since [CVE-2026-54330](<https://docs.ceph.com/en/latest/security/CVE-2026-54330/>), Kopia's plain-HTTP streaming signatures |
| `velero-plugin-for-aws` | Check [compatibility](<https://github.com/velero-io/velero-plugin-for-aws#compatibility>) with the chart's appVersion |
| `default` location | [Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) supplies environment credentials. Keep it writable for restores, expiry and rollback |
| `nas` location | Both schedules and the server default target it. An explicit `profile` makes the plugin and Kopia prefer ESO's `nas-velero` file over the Ceph environment |
| `velero-server` ServiceAccount | Restricts NAS egress to the server, agents, movers and maintenance Jobs |
| `defaultSnapshotMoveData`, `deployNodeAgent`, `uploaderType: kopia` | The mover streams each local CSI snapshot to S3, then deletes it |
| `volumeSnapshotLocation: []` | Replaces the chart's invalid placeholder, which fails every sync |
| `VolumeSnapshotClass` in `payload/platform/backup/volumesnapshotclass.yaml` | Check `velero.io/csi-volumesnapshot-class` for skipped volumes. `deletionPolicy: Delete` discards temporary snapshots after transfer |
| `snapshot-controller` Application | Installs [external-snapshotter](<https://github.com/kubernetes-csi/external-snapshotter>) and its CRDs. Patches harden it, match the image to the tag and restart a leader unable to renew its lease. [Renovate](<https://homelab.wlkr.ch/development/maintenance/index.md#automerge-policy>) moves both pins together; `pdb.yaml` protects drains |
| `rbac.clusterAdministrator` at the chart default | A restore re-creates any kind, RBAC included, and the API server refuses bindings granting rights the caller lacks |
| `schedules.daily` | [Scope](<https://homelab.wlkr.ch/operations/backups/index.md#velero>). Match `ttl` to [CloudNativePG](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#backups>)'s retention |
| `schedules.sessions` | `claude-*`, which `daily` excludes, without Secrets: their `ExternalSecret`s and `Certificate` recreate them. Velero cannot exclude a kind per namespace |
| Node agent `containerSecurityContext` | Root and capabilities stay: kopia reads every pod volume. Escalation is off, seccomp on |
| `configMaps.node-agent-config`, `--node-agent-configmap` | Data mover pods ignore `nodeAgent.priorityClassName`; this puts them in the backup [tier](<https://homelab.wlkr.ch/platform/index.md#priority-classes>) |
| `prometheusRule` | `VeleroBackupStorageLocationUnavailable` detects sustained validation failures per location. Schedule alerts cover failures, partial and overdue runs; `VeleroBackupInProgress` gates [Kured](<https://homelab.wlkr.ch/platform/kured/index.md#configuration>) |

### Repository password

Kopia encrypts every repository's volume data with one password from the Secret `velero-repo-credentials` (key `repository-password`). Velero creates a missing one with a compiled-in default, which protects nothing, so `payload/platform/backup/velero-repo-credentials.yaml` supplies it.

| Setting | Why |
| --- | --- |
| A `Password` generator and `PushSecret` writing `velero/repository` | A [generated secret](<https://homelab.wlkr.ch/platform/openbao/index.md#generated-secrets>): random, written once and in the OpenBao snapshot a fresh cluster's restore needs |
| `creationPolicy: Owner` on the `ExternalSecret` | ESO takes over the Secret Velero created at start-up and overwrites the default |
| `velero.io/exclude-from-backup` on the Secret | The resource backup shares a bucket with the repositories the password unlocks |
| Secrets in the resource backup | Namespace restores need generated Secrets. The tarball stores them as plaintext JSON; protect bucket access like unencrypted etcd |

Repositories keep their initial password, so a changed value makes every existing one unreachable; see [Re-initialising the repositories](<#re-initialising-the-repositories>).

## Usage

`Available` verifies listing only. Test the NAS with a random file:

1. Create two isolated scratch namespaces. The helper refuses existing ones. Require a completed upload and download with matching snapshot ID and SHA-256.

   ```bash
   uv run scripts/rehearse-velero.py --context <homelab-context>
   ```
2. Verify both namespace labels match the printed run before deleting them. Velero expires the test backup.

   ```bash
   kubectl get ns velero-nas-check velero-nas-restore -L homelab.wlkr.ch/velero-rehearsal
   kubectl delete ns velero-nas-check velero-nas-restore
   ```

## Health check

```bash
kubectl -n backup get backupstoragelocation       # Available
kubectl -n backup get backups.velero.io           # Completed, not PartiallyFailed
kubectl -n backup get volumesnapshotclass rook-ceph-block
kubectl -n backup get backuprepositories.velero.io  # Ready
kubectl -n backup get externalsecret velero-repo-credentials nas-velero   # SecretSynced
```

## Pitfalls

> [!WARNING]
>
> **`DataUpload` cancelled after `CreateContainerError`**
>
> containerd relabels the clone for SELinux per inode on each attempt; the kubelet abandons attempts at its runtime timeout until the inodes are cached; `dataMoverPrepareTimeout` allows the retries. Prune the volume (`kubelet_volume_stats_inodes_used`). Rehearse `backupPVC.readOnly` first: ceph-csi maps it read-only.

> [!WARNING]
>
> **Failed Kopia maintenance Jobs during a NAS outage**
>
> Maintenance retries between backups. Once `nas` is `Available`, require a successful Job after each repository's last failure. Compare `velero_repo_maintenance_failure_total` and `velero_repo_maintenance_success_total` by `repository_name`. Preserve repositories and credentials.

> [!WARNING]
>
> **`multiple DataUpload result cms found`**
>
> Exclude `backup`: Velero adds current transfers itself, and older ones make restores ambiguous even with a PVC selector. Use a clean backup. Preserve affected archives and repositories.

> [!WARNING]
>
> **Every `BackupRepository` NotReady, `Access Denied` on `kopia.blobcfg`**
>
> On Ceph, anonymous `minio-go` PUTs under `/offsite/backup.velero/kopia/` indicate a plain HTTP endpoint. Check `s3Url`.

> [!WARNING]
>
> **Every `BackupRepository` NotReady, `invalid repository password`**
>
> The password changed: OpenBao was rebuilt without its snapshot, `velero/repository` was deleted, or a backup on a fresh cluster initialised them with Velero's default before the unseal. Volume data stops and backups end `PartiallyFailed`. Restore the old value into OpenBao if it exists; otherwise re-initialise as below.

> [!WARNING]
>
> **`repository not initialized in the provided storage` after a bucket or prefix change**
>
> Changing an existing location can leave repositories `Ready` against an empty prefix. Add a distinct location instead. `<namespace>-nas-kopia` is created independently of `<namespace>-default-kopia`. Preserve both and their shared password.

> [!WARNING]
>
> **Every `BackupRepository` without a phase, `failed to wait BackupRepository`**
>
> Maintenance runs serially. A pod stuck in `CreateContainerConfigError` after a Secret rename blocks later Jobs and triggers `KubeContainerWaiting`. Fix the reference, delete the stuck Job, then restart `deploy/velero`.

## Recovery

### Re-initialising the repositories

Last resort after permanent password loss: discards **all Ceph Velero backups**. Never run during a migration or with recoverable backups.

1. Confirm the Secret carries the value from OpenBao, not Velero's default.

   ```bash
   kubectl -n backup get externalsecret velero-repo-credentials   # SecretSynced
   ```
2. Review locations. Repeat the deletion for each confirmed Ceph repository.

   ```bash
   kubectl -n backup get backuprepositories.velero.io
   kubectl -n backup delete backuprepositories.velero.io <namespace>-default-kopia
   ```
3. Empty the Ceph prefix with its own keys through the infra Gateway.

   ```bash
   export AWS_ACCESS_KEY_ID=$(kubectl -n backup get secret rook-ceph-object-user-object-store-backup.velero -o jsonpath='{.data.AccessKey}' | base64 -d)
   export AWS_SECRET_ACCESS_KEY=$(kubectl -n backup get secret rook-ceph-object-user-object-store-backup.velero -o jsonpath='{.data.SecretKey}' | base64 -d)
   export AWS_CONFIG_FILE=$(mktemp)    # path-style addressing, without touching ~/.aws
   printf '[default]\ns3 =\n    addressing_style = path\n' > "$AWS_CONFIG_FILE"
   aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 rm s3://offsite/backup.velero --recursive
   ```
4. Restart Velero and the node agents to drop cached repository connections.

   ```bash
   kubectl -n backup rollout restart deployment/velero daemonset/node-agent
   ```
5. Verify a new Ceph backup.

   ```bash
   velero -n backup backup create --storage-location default --snapshot-move-data --include-namespaces my-app
   kubectl -n backup get backups.velero.io               # Completed
   kubectl -n backup get backuprepositories.velero.io    # Ready
   ```

### Removing a deleted workload

A removed namespace leaves Kopia data in each location. Wait for dependent backups to expire. These commands cover Ceph only.

1. Delete the repository object and its finished maintenance Jobs.

   ```bash
   kubectl -n backup delete backuprepositories.velero.io <namespace>-default-kopia
   kubectl -n backup delete jobs -l velero.io/repo-name=<namespace>-default-kopia
   ```
2. List, then remove, its Kopia data with [step 3's exports](<#re-initialising-the-repositories>).

   ```bash
   aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 ls s3://offsite/backup.velero/kopia/<namespace>/ --recursive
   aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 rm s3://offsite/backup.velero/kopia/<namespace>/ --recursive
   ```
