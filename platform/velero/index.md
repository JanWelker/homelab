# Velero

[Velero](<https://velero.io/>) backs up objects and PVCs nightly to Ceph. The `nas` location supports independent [TrueNAS](<https://homelab.wlkr.ch/operations/backups/index.md#nas-buckets>) backups. See [coverage and restores](<https://homelab.wlkr.ch/operations/backups/index.md>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `backup` |
| Depends on | [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) for its S3 user and RBD snapshots |
| If it is down | Nightly backups stop; `VeleroBackupTooOld` fires |
| Health check | `kubectl -n backup get backupstoragelocation` reads `Available` |
| Files | [`payload/platform/velero/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/velero>), [`payload/platform/backup/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/backup>), [`payload/platform/snapshot-controller/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/snapshot-controller>) |

## Configuration

In `application.yaml`'s `valuesObject` unless a file is named:

| Setting | Why |
| --- | --- |
| Ceph `checksumAlgorithm` and HTTPS Gateway | RGW rejects trailing checksums and, since [CVE-2026-54330](<https://docs.ceph.com/en/latest/security/CVE-2026-54330/>), Kopia's plain-HTTP streaming signatures |
| `velero-plugin-for-aws` | Check [compatibility](<https://github.com/velero-io/velero-plugin-for-aws#compatibility>) with the chart's appVersion |
| `default` location | The [Ceph writer](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) supplies environment credentials. Keep this location writable until expired backups are collected |
| `nas` location | ESO renders `nas-velero` as an AWS credentials file. An explicit `profile` makes both the plugin and Kopia prefer it over the Ceph environment |
| `velero-server` ServiceAccount | Restricts NAS egress to the server, agents, movers and maintenance Jobs |
| `defaultSnapshotMoveData`, `deployNodeAgent`, `uploaderType: kopia` | A CSI snapshot lives in the same cluster; the data mover streams it into the bucket and deletes it |
| `volumeSnapshotLocation: []` | The chart's placeholder renders a `VolumeSnapshotLocation` the CRD rejects, failing every sync; Helm replaces lists, so the empty list removes it |
| `VolumeSnapshotClass` in `payload/platform/backup/volumesnapshotclass.yaml` | The `velero.io/csi-volumesnapshot-class` label is how Velero finds the class; without it volumes are skipped silently. `deletionPolicy: Delete`, because the durable copy is the data mover's. A `PartiallyFailed` backup with no volume data means the label is missing |
| `snapshot-controller` Application | Neither kubeadm nor Rook installs the CSI snapshot controller or CRDs the `VolumeSnapshotClass` needs. It applies the two kustomize directories of [kubernetes-csi/external-snapshotter](<https://github.com/kubernetes-csi/external-snapshotter>) at each tag in `backup`, patched with the hardening, a liveness probe restarting a leader that cannot renew its lease, and the tag's image, since upstream's Deployment names the previous image; Renovate moves the two together, see [Maintenance](<https://homelab.wlkr.ch/development/maintenance/index.md#automerge-policy>). `pdb.yaml` adds the PDB upstream lacks |
| `rbac.clusterAdministrator` at the chart default | A restore re-creates arbitrary kinds, RBAC included, and the API server refuses a binding granting rights the caller lacks |
| `schedules.daily` | Excludes what rebuilds from Git or a rescan, listed in [Backups](<https://homelab.wlkr.ch/operations/backups/index.md#velero>). Its `ttl` is the window [CloudNativePG](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#backups>)'s `retentionPolicy` mirrors |
| `schedules.sessions` | `claude-*`, which `daily` excludes, without Secrets: their `ExternalSecret`s and `Certificate` recreate them. Velero cannot exclude a kind per namespace |
| Node agent `containerSecurityContext` | Root and capabilities stay because kopia reads every pod volume; escalation is off and seccomp is on |
| `configMaps.node-agent-config`, `--node-agent-configmap` | Data mover pods ignore `nodeAgent.priorityClassName`; this puts them in the backup [tier](<https://homelab.wlkr.ch/platform/index.md#priority-classes>) |
| `prometheusRule` | `VeleroBackupStorageLocationUnavailable` detects sustained validation failures per location. Schedule alerts cover failures, partial and overdue runs; `VeleroBackupInProgress` gates [Kured](<https://homelab.wlkr.ch/platform/kured/index.md#configuration>) |

### Repository password

Kopia encrypts the volume data in every repository with one password, read from the Secret `velero-repo-credentials` (key `repository-password`) in Velero's namespace. When it is missing Velero creates it with a compiled-in default, which protects nothing, so `payload/platform/backup/velero-repo-credentials.yaml` supplies it.

| Setting | Why |
| --- | --- |
| A `Password` generator and `PushSecret` writing `velero/repository` | A [generated secret](<https://homelab.wlkr.ch/platform/openbao/index.md#generated-secrets>): random, written once, and in the OpenBao snapshot that a restore on a fresh cluster needs anyway |
| `creationPolicy: Owner` on the `ExternalSecret` | ESO takes over the Secret Velero created at start-up and overwrites the default |
| `velero.io/exclude-from-backup` on the Secret | The resource backup lands in the same bucket as the repositories the password unlocks |
| Secrets stay in the resource backup, outside `claude-*` | The tarball under `backups/` is not encrypted, so every backed-up `Secret` sits in the bucket as JSON. Excluding them would break a namespace restore: CloudNativePG, the bucket claims, cert-manager and Argo CD generate Secrets that exist nowhere else. Velero's prefix and every key that reads it are as sensitive as an unencrypted etcd |

A repository keeps the password it was initialised with, and all repositories share one, so a changed value makes every existing repository unreachable; see [Re-initialising the repositories](<#re-initialising-the-repositories>).

## Usage

Test the new location with a disposable PVC. Require a completed `DataUpload`, then [restore](<https://homelab.wlkr.ch/operations/backups/index.md#velero-restore>) into an empty scratch namespace and verify its contents. `Available` verifies listing only.

```bash
velero -n backup backup create manual-$(date +%s) --storage-location nas \
  --include-namespaces scratch --snapshot-move-data --wait
kubectl -n backup get datauploads.velero.io
```

## Health check

```bash
kubectl -n backup get backupstoragelocation       # Available
kubectl -n backup get backups.velero.io           # Completed, not PartiallyFailed
kubectl -n backup get volumesnapshotclass rook-ceph-block
kubectl -n backup get backuprepositories.velero.io  # Ready
kubectl -n backup get externalsecret velero-repo-credentials   # SecretSynced
```

## Pitfalls

> [!WARNING]
>
> **Every `BackupRepository` NotReady, `Access Denied` on `kopia.blobcfg`**
>
> Objects upload, volume data does not: RGW logs `PUT /offsite/backup.velero/kopia/...` from `minio-go` with no authenticated user while the AWS SDK's PUTs succeed. The S3 URL is plain HTTP again; see `s3Url` above.

> [!WARNING]
>
> **Every `BackupRepository` NotReady, `invalid repository password`**
>
> The password changed under existing repositories: OpenBao was rebuilt without its snapshot, `velero/repository` was deleted, or a backup ran on a fresh cluster before OpenBao was unsealed and initialised them with Velero's default. Volume data stops and backups end `PartiallyFailed`. Restore the old value into OpenBao if it exists anywhere; otherwise re-initialise as below.

> [!WARNING]
>
> **`repository not initialized in the provided storage` after a bucket or prefix change**
>
> Changing an existing location can leave repositories `Ready` against an empty prefix. Add a distinct location instead. `<namespace>-nas-kopia` is created independently of `<namespace>-default-kopia`. Preserve both and their shared password.

> [!WARNING]
>
> **Every `BackupRepository` without a phase, `failed to wait BackupRepository`**
>
> The repository controller waits for each maintenance job to finish, one at a time. A job whose pod cannot start, typically `CreateContainerConfigError` after the credentials Secret was renamed, blocks every other repository behind it; `KubeContainerWaiting` fires on the job's pod. Delete it, then restart `deploy/velero`.

## Recovery

### Re-initialising the repositories

Last resort after permanent password loss. This discards **all Ceph Velero backups**. Never run during a migration or with recoverable backups.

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
4. Restart Velero and the node agents, so no cached repository connection survives.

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

A removed namespace leaves its `BackupRepository` and its Kopia data in the bucket, which Velero never prunes.

1. Delete the repository object and its finished maintenance Jobs.

   ```bash
   kubectl -n backup delete backuprepositories.velero.io <namespace>-default-kopia
   kubectl -n backup delete jobs -l velero.io/repo-name=<namespace>-default-kopia
   ```
2. List, then remove, its Kopia data, with the exports from step 3 of [Re-initialising the repositories](<#re-initialising-the-repositories>).

   ```bash
   aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 ls s3://offsite/backup.velero/kopia/<namespace>/ --recursive
   aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 rm s3://offsite/backup.velero/kopia/<namespace>/ --recursive
   ```
