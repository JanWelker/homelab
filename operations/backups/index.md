# Backups & Recovery

## Current state

| Data | Backed up | How |
| --- | --- | --- |
| Kubernetes objects | Nightly | [Velero](<#velero>) to TrueNAS |
| Ceph RBD volumes (PVCs), Grafana dashboards | Nightly | Velero moves CSI snapshots to TrueNAS |
| PostgreSQL databases | Continuous WAL, nightly base backup | [Barman Cloud](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#backups>) to Ceph for point-in-time recovery; the instance PVCs go nightly to TrueNAS with Velero, and a [volume recovery](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>) from those is rehearsed by hand |
| etcd (raw) | Nightly | [CronJob](<#etcd>) straight to the NAS |
| OpenBao secrets | Nightly | [Raft snapshot CronJob](<#openbao>) straight to the NAS |
| OpenBao seal key | Manual, off-cluster | Written once to `output/credentials/openbao-seal.key` by `make bao-init` |
| Prometheus metrics | **No** | Its PVC carries `velero.io/exclude-from-backup`; they live for the `retention` in `payload/platform/monitoring/application.yaml` |
| Trivy reports and vulnerability database | **No** | `trivy-system` is excluded; the operator rescans and the server downloads the database |
| Everything in `payload/` | Yes | It is in Git |

## Backup chain

etcd, OpenBao and Velero upload to [NAS buckets](<#nas-buckets>), PostgreSQL to Ceph. With [Cloud Sync](<#off-cluster-copy>) disabled, losing Ceph leaves each database at its last recoverable Velero snapshot.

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

Schedules, in UTC, live in each CronJob, `payload/platform/velero/application.yaml` and each `ScheduledBackup`.

## What is not covered

**NAS downtime** interrupts direct backups and restores; PostgreSQL keeps archiving to Ceph. Losing the site takes both copies.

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

| Property | Value |
| --- | --- |
| Scope | Excludes [Velero's namespace](<https://homelab.wlkr.ch/platform/velero/index.md#pitfalls>), `kube-system`, `trivy-system`, events, session Secrets and objects labelled `velero.io/exclude-from-backup=true` |
| Destination | The `nas` [storage location](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>); `default` holds earlier Ceph backups |
| Encryption | Volume data only, with a password from OpenBao; Secrets in the resource backups are plain JSON — see [Repository password](<https://homelab.wlkr.ch/platform/velero/index.md#repository-password>) |

```bash
kubectl -n backup get schedules.velero.io,backups.velero.io
velero -n backup backup create manual-$(date +%s) --from-schedule velero-daily
```

To verify a backup reached the NAS:

1. Every eligible PVC, replicas included, has a `Completed` `DataUpload` under its namespace and name.

   ```bash
   kubectl -n backup get datauploads.velero.io -l velero.io/backup-name=<backup>
   ```
2. After the next [ZFS snapshot](<#nas-buckets>), in the `backup-velero` dataset's `.zfs/snapshot/<snapshot>/s3data`, `velero/kopia/` has a prefix per namespace from step 1, and `velero/backups/<backup>/` matches the live bucket in names and sizes. `<nas-endpoint>` is `S3_ENDPOINT` in `payload/platform/backup/nas-credentials.yaml`; the keys are those of [NAS buckets](<#nas-buckets>) step 2.

   ```bash
   ls -l velero/kopia/ velero/backups/<backup>/
   aws --endpoint-url <nas-endpoint> s3 ls s3://backup-velero/velero/backups/<backup>/
   ```
3. Every archive passes `gzip -t` (no output), and the resource archive's listing shows each database's `<cluster>-app` Secret and no [Ceph backup keys](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>).

   ```bash
   gzip -t velero/backups/<backup>/*.gz
   tar -tzf velero/backups/<backup>/<backup>.tar.gz | grep -e '-app\.json$' -e rook-ceph-object-user
   ```

## etcd

Velero restores *through* the API server, which is no use once it is gone (lost quorum, a corrupted data directory), so a CronJob snapshots etcd.

| Property | Value |
| --- | --- |
| Schedule | `payload/platform/backup/etcd-backup.yaml`: nightly, before Velero |
| Where it runs | A control-plane node, on the host network: etcd listens on `127.0.0.1`. It mounts only the CA certificate and the healthcheck client pair, since the directory also holds the CA and server keys |
| Verification | `etcdutl snapshot status` before upload, so a truncated snapshot fails the job instead of replacing a good backup |
| Destination | [NAS bucket](<#nas-buckets>) `backup-etcd` |

```bash
kubectl -n backup get cronjob etcd-backup
kubectl -n backup logs job/<most-recent-job> -c upload
```

### Defragmentation

The API server compacts etcd's history (`--etcd-compaction-interval`), but only a defragmentation shrinks the file, and `etcdDatabaseHighFragmentationRatio` fires once less than half of it is in use. `payload/platform/backup/etcd-defrag.yaml` runs `etcdctl defrag --cluster` nightly from a host-network pod like the backup's, printing `endpoint status` before and after to show the size reclaimed.

| Property | Why |
| --- | --- |
| Nightly | Sooner than churn crosses the alert's ratio, so the alert firing means a run failed or did not help |
| One member at a time | A member blocks for seconds while it rewrites its file; the other two keep quorum |
| Fails when a member is unreachable | `endpoint status --cluster` exits non-zero, so a degraded cluster is not defragmented |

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
| Login | Kubernetes auth as the `openbao-snapshot` role, which may only read `sys/storage/raft/snapshot`; `make bao-policies` writes it — see [Kubernetes auth](<https://homelab.wlkr.ch/platform/openbao/index.md#kubernetes-auth>). The token is revoked after the save |
| Verification | The archive must list its `SHA256SUMS`, so a truncated snapshot fails the job instead of replacing a good one |
| Destination | [NAS bucket](<#nas-buckets>) `backup-openbao` |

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

The snapshot holds all KV data plus policies, roles and mounts. It does **not** hold the seal key, without which it is useless — see [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#seal-key>).

## NAS buckets

The snapshot Jobs prune per `payload/platform/backup/nas-upload.yaml`; failed size checks or listings stop pruning. [Velero](<https://homelab.wlkr.ch/platform/velero/index.md>) manages its own repositories.

1. [Configure TrueNAS S3](<https://www.truenas.com/docs/scale/27/shares/s3objectstorage/configurings3objectstorage/>) with a trusted TLS listener matching `payload/platform/backup/nas-credentials.yaml`. Under **Shares → Object Storage (S3) Buckets → Add**, create `backup-etcd`, `backup-openbao` and `backup-velero` with **New Dataset** under an encrypted parent **outside the Cloud Sync destination**. Existing datasets are served read-only. Verify all buckets are enabled and share a recursive snapshot.
2. Give each bucket a dedicated owner and key without **Manage Buckets**. Keep recovery access independent of OpenBao: a copy of each key that survives losing the cluster, for the [etcd restore](<#etcd-restore>). Run `make bao-policies`, then `make bao-secrets` on the deployment host.
3. Before switching writers, require the three probes of `scripts/nas-s3-check.py` to pass isolation, multipart upload, readback and deletion: its Jobs `nas-check-{etcd,openbao,velero}-*` must each reach `Complete`; a `Failed` one says why in its log.

   ```bash
   kubectl -n backup wait --for=condition=Ready externalsecret/{nas-etcd,nas-openbao,nas-velero}
   uv run scripts/nas-s3-check.py | kubectl -n backup create -f -
   kubectl -n backup get jobs
   kubectl -n backup logs job/<failed-job>
   ```

   For `SignatureDoesNotMatch`, [rewrite the matching pair](<https://homelab.wlkr.ch/platform/openbao/index.md#rotating-a-credential>) before refreshing. `SecretSynced` confirms only a read; rerun the Jobs to verify S3 access.
4. Trigger both snapshot Jobs. Match independent downloads and each bucket's `.zfs/snapshot/<snapshot>/s3data/<key>` against the upload logs' SHA-256. Check `etcdutl snapshot status` and OpenBao's `SHA256SUMS`.
5. Rehearse both restores and monitor seven nightly runs. On failure, revert the writer change; retain Ceph users and snapshots.

   For OpenBao, use `aws` and Apple `container` on an encrypted Mac. Enter S3 credentials, then the seal key at the isolated server's hidden prompt. Restarting proves the key alone opens the restored storage.

   ```bash
   uv run scripts/rehearse-openbao.py <object-name> <upload-sha256>
   ```

## Off-cluster copy

The legacy `PULL` / `SYNC` mirrors `offsite`, including deletions. Its encrypted history ends at the last verified pull.

### Cloud Sync shutdown

1. Verify [NAS restores](<#nas-buckets>) and both [database rehearsals](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>). Snapshot the destination before and after the final successful pull. Compare prefixes and recheck direct uploads, including [Velero files](<#velero>).
2. Under **Data Protection → Cloud Sync Tasks**, disable the idle `offsite` task. Preserve its configuration, credential, dataset and snapshots. Leave both periodic snapshot tasks enabled.
3. Verify [archiving](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#health-check>) and subsequent uploads. Retain [Ceph writers and owner](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) for rollback and keep `default` writable through [garbage collection](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>).

TrueNAS blocks deletion of credentials referenced by Cloud Sync or Cloud Backup tasks, including disabled ones. Disabling tasks leaves Ceph keys valid. Protect older Velero archives containing Rook Secrets. Test [claim reconciliation](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#off-cluster-reader>) before rotating the owner.

### Cloud Sync rollback

1. Verify the [reader](<#checking-the-reader>) and source prefixes. If needed, restore the **Amazon S3** credential under **Credentials → Backup Credentials** from the `backup/offsite-bucket` Secret ([Ceph S3 access](<#ceph-s3-access>)).
2. Check the encrypted destination and its latest snapshot. **Dry Run** the pull and review deletions. Stop if the source is incomplete.
3. Enable the task, select **Run Now**, verify `SUCCESS` and compare objects before snapshotting. Reverting a writer also requires its Ceph prefix.

### Ceph S3 access

The `offsite-bucket` Secret holds `offsite-reader`'s keys: `bucketOwner: offsite-reader` in `payload/platform/backup/buckets.yaml` hands the claim that user's keys. Every Ceph `aws` command here and in [Velero](<https://homelab.wlkr.ch/platform/velero/index.md#recovery>) follows this block; a writer's keys replace the first two exports.

```bash
export AWS_ACCESS_KEY_ID=$(kubectl -n backup get secret offsite-bucket -o jsonpath='{.data.AWS_ACCESS_KEY_ID}' | base64 -d)
export AWS_SECRET_ACCESS_KEY=$(kubectl -n backup get secret offsite-bucket -o jsonpath='{.data.AWS_SECRET_ACCESS_KEY}' | base64 -d)
export AWS_CONFIG_FILE=$(mktemp)    # path-style addressing, without touching ~/.aws
printf '[default]\ns3 =\n    addressing_style = path\n' > "$AWS_CONFIG_FILE"
ceph_s3() { aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 "$@"; }
```

### Checking the reader

Inspect grants without credentials:

```bash
kubectl -n backup get objectbucketclaim offsite-bucket -o jsonpath='{.spec.additionalConfig.bucketPolicy}' | jq -r '.Statement[].Resource[]'
kubectl -n backup get cronjob offsite-policy
```

On the LAN, with [Ceph S3 access](<#ceph-s3-access>), expect only `offsite` with one prefix per writer:

```bash
ceph_s3 s3 ls                # offsite
ceph_s3 s3 ls s3://offsite/  # backup.velero/, <namespace>.db/, ...
```

### Copying the backups off the cluster

Before reinstalling, with [Ceph S3 access](<#ceph-s3-access>):

```bash
ceph_s3 s3 sync s3://offsite ./offsite
```

Keep the copy encrypted outside Git.

### Restoring from the copy

Restore direct uploads from their NAS buckets. Copy only verified database archives or older backups into a fresh `offsite`; never overlay live WAL.

1. Once Rook has bound `offsite-bucket` again, run the [Ceph S3 access](<#ceph-s3-access>) block.
2. Push the dataset's copy of a writer's prefix, mounted or copied from the NAS, back.

   ```bash
   ceph_s3 s3 sync ./<user> s3://offsite/<user>
   ```

## Ceph volumes

PVCs are covered by [Velero](<#velero>). Ceph's replication is not a backup: it survives a disk or node failing and nothing else. Almost every Application prunes (`kube-vip` is [the exception](<https://homelab.wlkr.ch/architecture/gitops/index.md#sync-policy>)), so removing a `PersistentVolumeClaim` from Git deletes the volume.

## Restoring

The commands follow upstream; the etcd sequence has not been exercised here.

### Database restore

Use [point-in-time restore](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#point-in-time-restore>) or rehearse [NAS volume recovery](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>).

### Velero restore

1. Choose a backup excluding Velero's namespace.

   ```bash
   velero -n backup backup get
   ```
2. Restore from it (`velero-sessions-*` for a `claude-*` namespace), scoped to what was lost; without `--include-namespaces` everything is restored, and existing objects are skipped, not overwritten. A PVC Argo CD has already re-created empty from Git is skipped with its data; step 3 shows whether that happened.

   ```bash
   velero -n backup restore create --from-backup velero-daily-<timestamp> \
     --include-namespaces my-app
   ```
3. Read the warnings and confirm the volume data came back: one `DataDownload` per restored volume, `Completed`.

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

1. From the deployment host, copy the newest snapshot in the [NAS bucket](<#nas-buckets>) `backup-etcd` to every control-plane node as `/var/lib/etcd-restore/snapshot.db`. Use the recovery key [kept independent of OpenBao](<#nas-buckets>) (step 2) and `S3_ENDPOINT` from `payload/platform/backup/nas-credentials.yaml`. Keys are `etcd-<UTC timestamp>.db`, so the last one listed is the newest.

   ```bash
   export AWS_ACCESS_KEY_ID=<recovery key id> AWS_SECRET_ACCESS_KEY=<recovery secret>
   export AWS_CONFIG_FILE=$(mktemp); printf '[default]\ns3 =\n    addressing_style = path\n' > "$AWS_CONFIG_FILE"
   aws --endpoint-url <S3_ENDPOINT> s3 ls s3://backup-etcd/    # last line: the newest
   aws --endpoint-url <S3_ENDPOINT> s3 cp s3://backup-etcd/etcd-<timestamp>.db snapshot.db
   scp snapshot.db core@<node>:/tmp/snapshot.db
   ssh core@<node> 'sudo mkdir -p /var/lib/etcd-restore && sudo install -m 0600 /tmp/snapshot.db /var/lib/etcd-restore/snapshot.db'
   ```

   Repeat the last two for every control-plane node.
2. On every control-plane node, stop the API server and etcd by moving their static pod manifests out, and wait until neither container is listed.

   ```bash
   sudo mkdir -p /root/manifests-stopped
   sudo mv /etc/kubernetes/manifests/{etcd,kube-apiserver}.yaml /root/manifests-stopped/
   sudo crictl ps --name 'etcd|kube-apiserver'    # empty
   ```
3. On every control-plane node, pull the etcd image the CronJob uses (tag in `payload/platform/backup/etcd-backup.yaml`); `ctr run` does not pull.

   ```bash
   sudo ctr -n k8s.io image pull registry.k8s.io/etcd:<tag>
   ```
4. On every control-plane node, restore into a new data directory with the `--name`, `--initial-cluster` and `--initial-advertise-peer-urls` values from that node's `/etc/kubernetes/manifests/etcd.yaml`, and one `--initial-cluster-token`, the same on every node and different from the old cluster's, so a member that missed the restore cannot rejoin.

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
4. When every `ExternalSecret` is Degraded, `make bao-init`, then either restore the OpenBao snapshot as above, which puts the old files back, or re-enter the typed secrets with `make bao-secrets` and let the `PushSecret`s generate the rest anew, losing whatever the old keys encrypted, Velero's volume backups among them.
5. Verify `nas` is Available and the original [repository password](<https://homelab.wlkr.ch/platform/velero/index.md#repository-password>) recovered. Wait for Velero to discover backups, then [restore](<#velero-restore>).
