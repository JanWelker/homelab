# Backups & Recovery

## Current state

| Data | Backed up | How |
| --- | --- | --- |
| Kubernetes objects | Nightly | [Velero](<#velero>) to TrueNAS |
| Ceph RBD volumes (PVCs) | Nightly | Velero moves CSI snapshots to TrueNAS |
| PostgreSQL databases | Continuous WAL, nightly base backup | [Barman Cloud](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#backups>) to Ceph for point-in-time recovery; nightly [volume recovery](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>) from TrueNAS |
| Grafana dashboards | Nightly | Its PVC is covered by the above |
| etcd (raw) | Nightly | [CronJob](<#etcd>) straight to the NAS |
| OpenBao secrets | Nightly | [Raft snapshot CronJob](<#openbao>) straight to the NAS |
| OpenBao seal key | Manual, off-cluster | Written once to `output/credentials/openbao-seal.key` by `make bao-init` |
| Prometheus metrics | **No** | Its PVC carries `velero.io/exclude-from-backup`; metrics live for the `retention` in `payload/platform/monitoring/application.yaml`, then are gone |
| Trivy reports and vulnerability database | **No** | `trivy-system` is excluded; the operator rescans and the server downloads the database again |
| Everything in `payload/` | Yes | It is in Git |

## Backup chain

etcd, OpenBao and Velero upload to [NAS buckets](<#nas-buckets>). PostgreSQL archives to Ceph. With [Cloud Sync](<#off-cluster-copy>) disabled, losing Ceph leaves each database at its last recoverable Velero snapshot.

```
flowchart LR
    subgraph cluster["Cluster, Ceph object store"]
        offsite[("offsite")]
        etcd["etcd-backup<br/>CronJob"]
        bao["openbao-snapshot<br/>CronJob"]
        velero["Velero<br/>schedules"]
        cnpg["CloudNativePG<br/>WAL + base backup"] -->|"&lt;namespace&gt;.db/"| offsite
    end
    subgraph nas["TrueNAS"]
        buckets[("backup-etcd<br/>backup-openbao<br/>backup-velero")] --> snaps["recursive<br/>ZFS snapshots"]
    end
    etcd --> buckets
    bao --> buckets
    velero --> buckets
    cnpg -->|"instance PVCs"| velero
```

| Step | Scheduled in | When |
| --- | --- | --- |
| etcd, OpenBao, Velero, databases | Their CronJobs, `payload/platform/velero/application.yaml` and each `ScheduledBackup`, in UTC | Nightly |
| Legacy [Cloud Sync](<#off-cluster-copy>) | TrueNAS | 07:00 local time when enabled |
| Periodic snapshots | TrueNAS | 09:00 local time, bucket datasets and retained pull destination |

Update these times when changing the NAS tasks.

## What is not covered

**NAS downtime** interrupts direct backups and restores. PostgreSQL keeps archiving to Ceph. Losing the site takes both copies.

Nothing backs up the deployment host's `output/` either:

| File | Holds | If lost |
| --- | --- | --- |
| `kubeconfig` | Admin credential | `make kubeconfig` |
| `credentials/openbao-seal.key`, `openbao-init.json` | OpenBao seal key, recovery shares | Gone, hence the [password manager](<https://homelab.wlkr.ch/platform/openbao/index.md#bootstrap>) |
| `credentials/openbao-operator.json` | OpenBao operator login | Recreate with a [root token](<https://homelab.wlkr.ch/platform/openbao/index.md#generating-a-root-token>) |
| `credentials/encryption_key` | etcd's Secret encryption key | Base64-encoded in every control plane's `/etc/kubernetes/enc/encryption-config.yaml`; restore it before `make config` renders a new one, or [rotate](<https://homelab.wlkr.ch/operations/encryption-key-rotation/index.md>) |
| `credentials/kubeadm_token_*`, `credentials/certificate_key` | Join credentials | `make config` generates and installs new ones |
| `credentials/ssh_host_<node>_ed25519` | Node SSH host key | Still in the node's `/etc/ssh/`; a new one from `make config` mismatches until the node is reinstalled |

Check `BackupCronJobStale`, `CNPGBackupStale` and [Velero alerts](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>).

## Velero

[Velero](<https://velero.io/>) backs up Kubernetes objects and volume data [nightly](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>).

| Property | Value |
| --- | --- |
| Schedule | `schedules` in `payload/platform/velero/application.yaml` sets nightly backups and their `ttl` |
| Scope | Excludes [Velero's namespace](<https://homelab.wlkr.ch/platform/velero/index.md#pitfalls>), `kube-system`, `trivy-system`, events, session Secrets and objects labelled `velero.io/exclude-from-backup=true`, including [Ceph backup keys](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) |
| Destination | [Storage locations](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>): `nas` for new backups, `default` for earlier Ceph backups |
| Volume data | Kopia streams CSI snapshots to S3, then Velero deletes the snapshots |
| Encryption | Volume data only, with a password from OpenBao a restore needs; Secrets in the resource backups are plain JSON — see [Repository password](<https://homelab.wlkr.ch/platform/velero/index.md#repository-password>) |

Match both schedules' completed uploads to eligible PVCs by namespace and name, including replicas. In the next [ZFS snapshot](<#nas-buckets>), check `velero/kopia/` and compare each `velero/backups/<backup>/` archive and `velero-backup.json` with the live bucket. Test gzip integrity without extracting Secrets.

```bash
kubectl -n backup get schedules.velero.io,backups.velero.io
kubectl -n backup get datauploads.velero.io -l velero.io/backup-name=<backup>
velero -n backup backup create manual-$(date +%s) --from-schedule velero-daily
```

## etcd

Velero restores *through* the API server, which is no use with no API server left (lost quorum, a corrupted data directory). For that a CronJob snapshots etcd.

| Property | Value |
| --- | --- |
| Schedule | `payload/platform/backup/etcd-backup.yaml`: nightly, before Velero |
| Where it runs | Any control-plane node, on the host network: etcd listens on `127.0.0.1` and its client certs are on the node. It mounts the CA certificate and the healthcheck client pair, never the directory, which also holds the CA and server keys |
| Verification | `etcdutl snapshot status` before upload, so a truncated snapshot fails the job instead of replacing a good backup |
| Destination | [NAS bucket](<#nas-buckets>) `backup-etcd` |

```bash
kubectl -n backup get cronjob etcd-backup
kubectl -n backup logs job/<most-recent-job> -c upload
```

### Defragmentation

The API server compacts etcd's history (`--etcd-compaction-interval`), but compaction only frees pages inside the database file; the file itself never shrinks until a member is defragmented, and once less than half of it is in use `etcdDatabaseHighFragmentationRatio` fires. A second CronJob in `payload/platform/backup/etcd-defrag.yaml` runs `etcdctl defrag --cluster` nightly from the same kind of host-network pod as the backup and prints `endpoint status` before and after so the log shows the size reclaimed.

| Property | Why |
| --- | --- |
| Nightly | Sooner than this cluster's churn crosses the alert's ratio, so the alert firing means a run failed or did not help, not that the next one is due |
| One member at a time | A member blocks for seconds while it rewrites its file; the other two keep quorum |
| Fails when a member is unreachable | `endpoint status --cluster` exits non-zero, so a cluster already short of a member is not defragmented |

```bash
kubectl -n backup get cronjob etcd-defrag
kubectl -n backup create job --from=cronjob/etcd-defrag etcd-defrag-manual
kubectl -n backup logs job/etcd-defrag-manual
```

### Taking one by hand

Run the nightly job now; it uploads like any other night.

```bash
kubectl -n backup create job --from=cronjob/etcd-backup etcd-backup-manual
kubectl -n backup wait --for=condition=complete job/etcd-backup-manual --timeout=10m
kubectl -n backup logs job/etcd-backup-manual -c upload
```

## OpenBao

A CronJob in `payload/platform/backup/openbao-snapshot.yaml` saves a Raft snapshot nightly, between the etcd snapshot and Velero.

| Property | Value |
| --- | --- |
| Login | Kubernetes auth as the `openbao-snapshot` role, whose policy reads `sys/storage/raft/snapshot` and nothing else; `make bao-policies` writes it — see [Kubernetes auth](<https://homelab.wlkr.ch/platform/openbao/index.md#kubernetes-auth>). The token is revoked when the snapshot is saved |
| Verification | The archive must list its `SHA256SUMS`, so a truncated snapshot fails the job instead of replacing a good one |
| Destination | [NAS bucket](<#nas-buckets>) `backup-openbao` |
| CLI version | The job's image is grouped with the server's tag in Renovate, so the CLI never lags the server |

```bash
kubectl -n backup get cronjob openbao-snapshot
kubectl -n backup create job --from=cronjob/openbao-snapshot openbao-snapshot-manual
kubectl -n backup logs job/openbao-snapshot-manual -c snapshot
```

By hand, with a token that may read the snapshot:

```bash
kubectl -n openbao exec -it openbao-0 -- bao operator raft snapshot save /tmp/snapshot.bao
kubectl -n openbao cp openbao-0:/tmp/snapshot.bao ./openbao-snapshot.bao
```

The snapshot holds all KV data plus policies, roles and mounts. It does **not** hold the seal key and is useless without it — see [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#seal-key>).

## Off-cluster copy

Direct uploads are independent of TrueNAS Cloud Sync. Its legacy `PULL`, `SYNC` task mirrors `offsite`, including deletions. Treat the encrypted destination as history through the last verified pull.

### Cloud Sync shutdown

1. Verify [NAS restores](<#nas-buckets>), both [database rehearsals](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>) and [Velero snapshot files](<#velero>). Check the last successful pull and a subsequent snapshot of its destination. Confirm all direct backups survived the pull.
2. In **Data Protection → Cloud Sync Tasks**, confirm the `offsite` pull is idle and turn off **Enable**. Preserve its dataset, snapshots and task configuration. Leave both periodic snapshot tasks enabled.
3. Verify [archiving](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#health-check>) and the next direct uploads. Keep [Ceph writers and the owner](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) for rollback. Keep `default` writable through [Velero garbage collection](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>).

Disabling the task leaves credentials valid. Protect existing Velero archives containing Rook Secrets. Rotate the owner separately after testing [claim reconciliation](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#off-cluster-reader>).

### Cloud Sync rollback

1. Verify the [reader](<#checking-the-reader>) and source prefixes. If needed, restore the **Amazon S3** credential under **Credentials → Backup Credentials** from the `backup/offsite-bucket` Secret using the reader endpoint and region.
2. Check the encrypted destination and its latest snapshot. **Dry Run** the pull and review deletions. Stop if the source is incomplete.
3. Enable the task, select **Run Now**, verify `SUCCESS` and compare objects before snapshotting. Reverting a writer also requires its Ceph prefix.

### NAS buckets

The snapshot Jobs use `payload/platform/backup/nas-upload.yaml` for retention. Failed size checks or listings stop pruning. [Velero](<https://homelab.wlkr.ch/platform/velero/index.md>) manages its own repositories.

1. [Configure TrueNAS S3](<https://www.truenas.com/docs/scale/27/shares/s3objectstorage/configurings3objectstorage/>) with a trusted TLS listener matching `payload/platform/backup/nas-credentials.yaml`. Under **Shares → Object Storage (S3) Buckets → Add**, create `backup-etcd`, `backup-openbao` and `backup-velero` with **New Dataset** under an encrypted parent **outside the Cloud Sync destination**. Existing datasets are served read-only. Verify all buckets are enabled and share a recursive snapshot.
2. Give each bucket a dedicated owner and key without **Manage Buckets**. Keep recovery access independent of OpenBao. Run `make bao-policies`, then `make bao-secrets` on the deployment host.
3. Before switching writers, require all probes to pass isolation, multipart upload, readback and deletion.

   ```bash
   kubectl -n backup wait --for=condition=Ready externalsecret/{nas-etcd,nas-openbao,nas-velero}
   uv run scripts/nas-s3-check.py | kubectl -n backup create -f -
   kubectl -n backup get jobs
   ```

   For `SignatureDoesNotMatch`, [rewrite the matching pair](<https://homelab.wlkr.ch/platform/openbao/index.md#rotating-a-credential>) before refreshing. `SecretSynced` confirms a successful read; rerun the Jobs to verify S3 access.
4. Trigger both snapshot Jobs. Match independent downloads and each bucket's `.zfs/snapshot/<snapshot>/s3data/<key>` against the upload logs' SHA-256. Check `etcdutl snapshot status` and OpenBao's `SHA256SUMS`.
5. Rehearse both restores and monitor seven nightly runs. On failure, revert the writer change; retain Ceph users and snapshots.

   For OpenBao, use `aws` and Apple `container` on an encrypted Mac. Enter S3 credentials, then the seal key at the isolated server's hidden prompt. Restarting proves the key alone opens the restored storage.

   ```bash
   uv run scripts/rehearse-openbao.py <object-name> <upload-sha256>
   ```

### Checking the reader

Inspect grants without retrieving credentials:

```bash
kubectl -n backup get objectbucketclaim offsite-bucket -o jsonpath='{.spec.additionalConfig.bucketPolicy}' | jq -r '.Statement[].Resource[]'
kubectl -n backup get cronjob offsite-policy
```

On the LAN export the reader's `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. Expect only `offsite`, with one prefix per writer:

```bash
export AWS_CONFIG_FILE=$(mktemp)    # path-style addressing, without touching ~/.aws
printf '[default]\ns3 =\n    addressing_style = path\n' > "$AWS_CONFIG_FILE"
aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 ls                # offsite
aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 ls s3://offsite/   # backup.velero/, <namespace>.db/, ...
```

### Copying the backups off the cluster

Before reinstalling, use the reader configuration above:

```bash
aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 sync s3://offsite ./offsite
```

Keep the copy encrypted outside Git.

### Restoring from the copy

Restore direct uploads from their NAS buckets. Copy only verified database archives or older backups into a fresh `offsite`. Never overlay live WAL.

1. Once Rook has bound `offsite-bucket` again, export its keys and the path-style config.

   ```bash
   export AWS_ACCESS_KEY_ID=$(kubectl -n backup get secret offsite-bucket -o jsonpath='{.data.AWS_ACCESS_KEY_ID}' | base64 -d)
   export AWS_SECRET_ACCESS_KEY=$(kubectl -n backup get secret offsite-bucket -o jsonpath='{.data.AWS_SECRET_ACCESS_KEY}' | base64 -d)
   export AWS_CONFIG_FILE=$(mktemp)
   printf '[default]\ns3 =\n    addressing_style = path\n' > "$AWS_CONFIG_FILE"
   ```
2. Push the dataset's copy of a writer's prefix, mounted or copied from the NAS, back into the bucket.

   ```bash
   aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 s3 sync ./<user> s3://offsite/<user>
   ```

## Ceph volumes

PVCs are covered by [Velero](<#velero>). Ceph's own replication is not a backup: it spreads each block across OSDs, which survives a disk or node failing and nothing else. Almost every Application runs with `prune: true` (`kube-vip` is [the exception](<https://homelab.wlkr.ch/architecture/gitops/index.md#sync-policy>)), so removing a `PersistentVolumeClaim` from Git deletes the volume.

## Restoring

The commands follow upstream; the etcd sequence has not been exercised here.

### Database restore

Use [point-in-time restore](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#point-in-time-restore>) or rehearse [NAS volume recovery](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>).

### Velero restore

1. Choose a backup that excludes Velero's namespace.

   ```bash
   velero -n backup backup get
   ```
2. Restore from it (`velero-sessions-*` for a `claude-*` namespace), scoped to what was lost; without `--include-namespaces` everything in the backup is restored, and existing objects are skipped, not overwritten. A PVC Argo CD has already re-created empty from Git is skipped too, and its data with it; step 3 shows whether that happened.

   ```bash
   velero -n backup restore create --from-backup velero-daily-<timestamp> \
     --include-namespaces my-app
   ```
3. Watch it finish, read the warnings, and confirm the volume data came back: one `DataDownload` per restored volume, `Completed`.

   ```bash
   velero -n backup restore describe <restore-name>
   velero -n backup restore logs <restore-name>
   kubectl -n backup get datadownloads.velero.io
   ```

### OpenBao snapshot restore

Needs an initialised cluster and a root token from [Generating a root token](<https://homelab.wlkr.ch/platform/openbao/index.md#generating-a-root-token>). `-force` lets a snapshot from a *different* cluster (a fresh `bao operator init`) load; afterwards its recovery shares and operator login apply, not the new cluster's. It opens only with the seal key it was taken under.

1. Copy the snapshot in.

   ```bash
   kubectl -n openbao cp ./openbao-snapshot.bao openbao-0:/tmp/snapshot.bao
   ```
2. Restore it.

   ```bash
   kubectl -n openbao exec -it openbao-0 -- \
     env BAO_TOKEN=<root-token> bao operator raft snapshot restore -force /tmp/snapshot.bao
   ```
3. Confirm it stayed unsealed; sealed, the Secret holds [another key](<https://homelab.wlkr.ch/platform/openbao/index.md#a-sealed-replica>).

   ```bash
   kubectl -n openbao exec openbao-0 -- bao status   # Sealed: false
   ```
4. Put the old share and operator files in place of the new ones, which authorise nothing any more; every later `make bao-*` reads them.

   ```bash
   mv <old openbao-init.json> output/credentials/openbao-init.json
   mv <old openbao-operator.json> output/credentials/openbao-operator.json
   ```

### etcd restore

Every etcd member restores from the same snapshot, then all three static pods come back together. Flatcar ships no `etcdutl`, so run it from the etcd image the CronJob uses. Upstream: [Restoring an etcd cluster](<https://kubernetes.io/docs/tasks/administer-cluster/configure-upgrade-etcd/#restoring-an-etcd-cluster>).

1. Copy the snapshot, from the [NAS bucket](<#nas-buckets>) `backup-etcd`, to every control-plane node as `/var/lib/etcd-restore/snapshot.db`.
2. On every control-plane node, stop the API server and etcd by moving their static pod manifests out, and wait until neither container is listed.

   ```bash
   sudo mkdir -p /root/manifests-stopped
   sudo mv /etc/kubernetes/manifests/{etcd,kube-apiserver}.yaml /root/manifests-stopped/
   sudo crictl ps --name 'etcd|kube-apiserver'    # empty
   ```
3. On every control-plane node, pull the etcd image the CronJob uses (the tag is in `payload/platform/backup/etcd-backup.yaml`). Only the node that last ran the CronJob has it; `ctr run` does not pull.

   ```bash
   sudo ctr -n k8s.io image pull registry.k8s.io/etcd:<tag>
   ```
4. On every control-plane node, restore into a new data directory with the `--name`, `--initial-cluster` and `--initial-advertise-peer-urls` values from that node's `/etc/kubernetes/manifests/etcd.yaml`, and one `--initial-cluster-token` that is the same on every node and differs from the old cluster's, so a member that missed the restore cannot rejoin the new one.

   ```bash
   sudo ctr -n k8s.io run --rm \
     --mount type=bind,src=/var/lib/etcd-restore,dst=/restore,options=rbind:rw \
     registry.k8s.io/etcd:<tag> etcd-restore \
     etcdutl snapshot restore /restore/snapshot.db --data-dir /restore/etcd \
       --name <node> --initial-cluster <name=https://ip:2380,...> \
       --initial-cluster-token <new-token> \
       --initial-advertise-peer-urls https://<node-ip>:2380
   ```
5. Swap the data directory in, keeping the old one and its ownership.

   ```bash
   sudo mv /var/lib/etcd /var/lib/etcd.bak
   sudo mv /var/lib/etcd-restore/etcd /var/lib/etcd
   sudo chown -R --reference=/var/lib/etcd.bak /var/lib/etcd
   ```
6. Put the manifests back on every node, then confirm.

   ```bash
   sudo mv /root/manifests-stopped/*.yaml /etc/kubernetes/manifests/
   kubectl get nodes
   kubectl -n argocd get applications     # ArgoCD reconverges from Git
   ```

### Rebuild from scratch

1. Have Git, the OpenBao seal key, recovery shares and operator login, the latest Raft snapshot and independent [NAS access](<#nas-buckets>). An etcd snapshot saves reissuing certificates.
2. Put the old `openbao-seal.key` into `output/credentials/`, the key the snapshot needs, and move the old `openbao-init.json` and `openbao-operator.json` out: `make bao-init` refuses while either exists.
3. Provision the cluster per the [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md>) from step 1.
4. When every `ExternalSecret` is Degraded, `make bao-init`, then either restore the OpenBao snapshot as above, which puts the old files back, or re-enter the typed secrets with `make bao-secrets` and let the `PushSecret`s generate the rest anew — which loses whatever was encrypted with the old keys, Velero's volume backups among them.
5. Verify `nas` is Available and the original [repository password](<https://homelab.wlkr.ch/platform/velero/index.md#repository-password>) recovered. Wait for Velero to discover backups, then [restore](<#velero-restore>).
