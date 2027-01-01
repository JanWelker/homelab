# Backups & Recovery

## Current state

| Data | Backed up | How |
| --- | --- | --- |
| Kubernetes objects | Nightly | [Velero](<#velero>) to TrueNAS |
| Ceph RBD volumes (PVCs), Grafana dashboards | Nightly | Velero moves CSI snapshots to TrueNAS |
| PostgreSQL databases | Continuous WAL, nightly base backup | [Barman Cloud](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#backups>) to Ceph for point-in-time recovery; the instance PVCs go nightly to TrueNAS with Velero, with a [volume recovery](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>) rehearsed by hand |
| etcd (raw) | Nightly | [CronJob](<#etcd>) straight to the NAS |
| OpenBao secrets | Nightly | [Raft snapshot CronJob](<#openbao>) straight to the NAS |
| OpenBao seal key | Manual, off-cluster | Written once by `make bao-init` to `output/credentials/openbao-seal.key` |
| Prometheus metrics | **No** | Its PVC carries `velero.io/exclude-from-backup`; they live for the `retention` in `payload/platform/monitoring/application.yaml` |
| Trivy reports and vulnerability database | **No** | `trivy-system` is excluded; both are regenerated |
| Everything in `payload/` | Yes | It is in Git |

## Backup chain

etcd, OpenBao and Velero upload to [NAS buckets](<#nas-buckets>), PostgreSQL to Ceph. With [Cloud Sync](<#off-cluster-copy>) disabled, losing Ceph leaves each database at its last Velero snapshot.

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

Schedules (UTC) live in each CronJob, `payload/platform/velero/application.yaml` and each `ScheduledBackup`.

## What is not covered

**NAS downtime** interrupts direct backups and restores; PostgreSQL keeps archiving to Ceph. Losing the site takes both.

Nothing backs up the deployment host's `output/`:

| File | Holds | If lost |
| --- | --- | --- |
| `kubeconfig` | Admin credential | `make kubeconfig` |
| `credentials/openbao-seal.key`, `openbao-init.json` | OpenBao seal key, recovery shares | Gone, hence the [password manager](<https://homelab.wlkr.ch/platform/openbao/index.md#bootstrap>) |
| `credentials/openbao-operator.json` | OpenBao operator login | Recreate with a [root token](<https://homelab.wlkr.ch/platform/openbao/index.md#generating-a-root-token>) |
| `credentials/encryption_key` | etcd's Secret encryption key | Base64 in every control plane's `/etc/kubernetes/enc/encryption-config.yaml`; restore it before `make config` renders a new one, or [rotate](<https://homelab.wlkr.ch/operations/encryption-key-rotation/index.md>) |
| `credentials/kubeadm_token_*`, `credentials/certificate_key` | Join credentials | `make config` installs new ones |
| `credentials/ssh_host_<node>_ed25519` | Node SSH host key | Still in the node's `/etc/ssh/`; a new one mismatches until reinstall |

Check `BackupCronJobStale`, `CNPGBackupStale` and [Velero alerts](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>).

## Velero

| Property | Value |
| --- | --- |
| Scope | Excludes [Velero's namespace](<https://homelab.wlkr.ch/platform/velero/index.md#pitfalls>), `kube-system`, `trivy-system`, events, session Secrets and objects labelled `velero.io/exclude-from-backup=true` |
| Destination | The `nas` [location](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>); `default` holds earlier Ceph backups |
| Encryption | Volume data only, with a password from OpenBao; resource backups hold Secrets as plain JSON — see [Repository password](<https://homelab.wlkr.ch/platform/velero/index.md#repository-password>) |

```bash
kubectl -n backup get schedules.velero.io,backups.velero.io
velero -n backup backup create manual-$(date +%s) --from-schedule velero-daily
```

To verify a backup reached the NAS:

1. Every eligible PVC, replicas included, has a `Completed` `DataUpload`.

   ```bash
   kubectl -n backup get datauploads.velero.io -l velero.io/backup-name=<backup>
   ```
2. After the next [ZFS snapshot](<#nas-buckets>), in the `backup-velero` dataset's `.zfs/snapshot/<snapshot>/s3data`, `velero/kopia/` has a prefix per namespace from step 1, and `velero/backups/<backup>/` matches the live bucket in names and sizes. `<nas-endpoint>` is `S3_ENDPOINT` in `payload/platform/backup/nas-credentials.yaml`; the keys are [NAS buckets](<#nas-buckets>) step 2's.

   ```bash
   ls -l velero/kopia/ velero/backups/<backup>/
   aws --endpoint-url <nas-endpoint> s3 ls s3://backup-velero/velero/backups/<backup>/
   ```
3. Every `.gz` archive passes `gzip -t` (no output), and the resource archive's member names, as `resources/secrets/namespaces/<namespace>/<name>.json`, show each database's `<cluster>-app` Secret and no [Ceph backup keys](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>). Never extract.

   ```bash
   gzip -t velero/backups/<backup>/*.gz
   tar -tzf velero/backups/<backup>/<backup>.tar.gz | grep -E 'resources/secrets/namespaces/[^/]+/(.*-app|rook-ceph-object-user-.*)\.json$'
   ```

   Exercised ([evidence](<https://github.com/JanWelker/homelab/pull/2034#issuecomment-8233028428>)): `gzip -t` in a snapshot; a listing of a live archive. This `grep` and a listing inside a snapshot are unrun.

## etcd

Velero restores through the API server, useless once it is gone (lost quorum, a corrupted data directory), so a CronJob snapshots etcd.

| Property | Value |
| --- | --- |
| Schedule | `payload/platform/backup/etcd-backup.yaml`: nightly, before Velero |
| Where it runs | A control-plane node on the host network, as etcd listens on `127.0.0.1`; it mounts only the CA certificate and healthcheck client pair |
| Verification | `etcdutl snapshot status` before upload, so a truncated snapshot fails the job |
| Destination | [NAS bucket](<#nas-buckets>) `backup-etcd` |

To run it now:

```bash
kubectl -n backup get cronjob etcd-backup
kubectl -n backup logs job/<most-recent-job> -c upload
kubectl -n backup create job --from=cronjob/etcd-backup etcd-backup-manual
kubectl -n backup wait --for=condition=complete job/etcd-backup-manual --timeout=10m
kubectl -n backup logs job/etcd-backup-manual -c upload
```

### Defragmentation

Compaction (`--etcd-compaction-interval`) does not shrink the file; only defragmentation does, and `etcdDatabaseHighFragmentationRatio` fires once less than half of it is in use. `payload/platform/backup/etcd-defrag.yaml` runs `etcdctl defrag --cluster` nightly from a host-network pod, printing `endpoint status` before and after.

| Property | Why |
| --- | --- |
| Nightly | Sooner than churn crosses the ratio, so the alert means a run failed or did not help |
| One member at a time | A member blocks for seconds while rewriting its file; the other two keep quorum |
| Fails on an unreachable member | `endpoint status --cluster` exits non-zero: a degraded cluster is not defragmented |

```bash
kubectl -n backup get cronjob etcd-defrag
kubectl -n backup create job --from=cronjob/etcd-defrag etcd-defrag-manual
kubectl -n backup logs job/etcd-defrag-manual
```

## OpenBao

A CronJob in `payload/platform/backup/openbao-snapshot.yaml` saves a Raft snapshot nightly, between the etcd snapshot and Velero.

| Property | Value |
| --- | --- |
| Login | Kubernetes auth as the `openbao-snapshot` role, which may only read `sys/storage/raft/snapshot`; `make bao-policies` writes it — see [Kubernetes auth](<https://homelab.wlkr.ch/platform/openbao/index.md#kubernetes-auth>). The token is revoked after |
| Verification | The archive must list its `SHA256SUMS`, so a truncated snapshot fails the job |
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

The snapshot holds all KV data, policies, roles and mounts, but **not** the seal key it is useless without — see [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#seal-key>).

## NAS buckets

The snapshot Jobs prune per `payload/platform/backup/nas-upload.yaml`; a failed size check or listing stops pruning. [Velero](<https://homelab.wlkr.ch/platform/velero/index.md>) prunes its own.

1. [Configure TrueNAS S3](<https://www.truenas.com/docs/scale/27/shares/s3objectstorage/configurings3objectstorage/>) with a trusted TLS listener matching `payload/platform/backup/nas-credentials.yaml`. Under **Shares → Object Storage (S3) Buckets → Add**, create `backup-etcd`, `backup-openbao` and `backup-velero` with **New Dataset** under an encrypted parent **outside the Cloud Sync destination**; existing datasets are served read-only. Verify all are enabled and share a recursive snapshot.
2. Give each bucket a dedicated owner and key without **Manage Buckets**. Keep a copy of each key for the [etcd restore](<#etcd-restore>) in an operator-held store that survives losing the cluster, OpenBao and `output/`. This repository names no store and holds no key; the operator records outside Git where it is, who can open it and when last retrieved. Replace the copy on every rotation and prove it by listing the bucket from a machine without cluster access. Run `make bao-policies`, then `make bao-secrets` on the deployment host.
3. Before switching writers, the three probes of `scripts/nas-s3-check.py` must pass isolation, multipart upload, readback and deletion: each Job `nas-check-{etcd,openbao,velero}-*` reaches `Complete`; a `Failed` one's log says why.

   ```bash
   kubectl -n backup wait --for=condition=Ready externalsecret/{nas-etcd,nas-openbao,nas-velero}
   uv run scripts/nas-s3-check.py | kubectl -n backup create -f -
   kubectl -n backup get jobs
   kubectl -n backup logs job/<failed-job>
   ```

   For `SignatureDoesNotMatch`, [rewrite the matching pair](<https://homelab.wlkr.ch/platform/openbao/index.md#rotating-a-credential>) before refreshing. `SecretSynced` confirms only a read; rerun the Jobs.
4. Trigger both snapshot Jobs. Match independent downloads and each bucket's `.zfs/snapshot/<snapshot>/s3data/<key>` against the upload logs' SHA-256, then check `etcdutl snapshot status` and OpenBao's `SHA256SUMS`.
5. Rehearse both restores and monitor seven nightly runs. On failure, revert the writer change; retain Ceph users and snapshots.

   For OpenBao, use `aws` and Apple `container` on an encrypted Mac. Enter S3 credentials, then the seal key at the hidden prompt; a restart proves the key alone opens the restored storage.

   ```bash
   uv run scripts/rehearse-openbao.py <object-name> <upload-sha256>
   ```

## Off-cluster copy

**Cloud Sync is disabled.** The operator disabled the `offsite` task (`PULL` / `SYNC`, mirroring deletions) after a verified final pull. The task, credential, encrypted dataset and both snapshots around that pull (`before-cloud-sync-retirement`, `after-final-cloud-sync`) stay for [rollback](<#cloud-sync-rollback>).

### Cloud Sync shutdown

1. Verify [NAS restores](<#nas-buckets>) and both [database rehearsals](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>). Snapshot the destination before and after the final successful pull, compare prefixes and recheck direct uploads, [Velero files](<#velero>) included.
2. Under **Data Protection → Cloud Sync Tasks**, disable the idle `offsite` task. Preserve its configuration, credential, dataset and snapshots, and leave both periodic snapshot tasks enabled.
3. Verify [archiving](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#health-check>) and later uploads. Retain [Ceph writers and owner](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) for rollback; keep `default` writable through [garbage collection](<https://homelab.wlkr.ch/platform/velero/index.md#configuration>).

TrueNAS blocks deleting credentials that any Cloud Sync or Cloud Backup task references, disabled included; Ceph keys stay valid and older Velero archives with Rook Secrets stay sensitive. Test [claim reconciliation](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#off-cluster-reader>) before rotating the owner.

### Cloud Sync rollback

1. Verify the [reader](<#checking-the-reader>) and source prefixes. If needed, restore the **Amazon S3** credential under **Credentials → Backup Credentials** from the `backup/offsite-bucket` Secret ([Ceph S3 access](<#ceph-s3-access>)).
2. Check the encrypted destination's latest snapshot. **Dry Run** the pull, review deletions and stop if the source is incomplete.
3. Enable the task, **Run Now**, verify `SUCCESS` and compare objects before snapshotting. Reverting a writer also requires its Ceph prefix.

### Ceph S3 access

The `offsite-bucket` Secret holds `offsite-reader`'s keys, through `bucketOwner: offsite-reader` in `payload/platform/backup/buckets.yaml`. Every Ceph `aws` command here and in [Velero](<https://homelab.wlkr.ch/platform/velero/index.md#recovery>) follows this block; a writer's keys replace the first two exports.

```bash
export AWS_ACCESS_KEY_ID=$(kubectl -n backup get secret offsite-bucket -o jsonpath='{.data.AWS_ACCESS_KEY_ID}' | base64 -d)
export AWS_SECRET_ACCESS_KEY=$(kubectl -n backup get secret offsite-bucket -o jsonpath='{.data.AWS_SECRET_ACCESS_KEY}' | base64 -d)
export AWS_CONFIG_FILE=$(mktemp)    # path-style addressing, without touching ~/.aws
printf '[default]\ns3 =\n    addressing_style = path\n' > "$AWS_CONFIG_FILE"
ceph_s3() { aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 "$@"; }
```

### Checking the reader

Without credentials, inspect grants:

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

Keep it encrypted, outside Git.

### Restoring from the copy

Restore direct uploads from their NAS buckets. Copy only verified database archives or older backups into a fresh `offsite`, never over live WAL.

1. Once Rook has bound `offsite-bucket` again, run the [Ceph S3 access](<#ceph-s3-access>) block.
2. Push the dataset's copy of a writer's prefix, mounted or copied from the NAS, back.

   ```bash
   ceph_s3 s3 sync ./<user> s3://offsite/<user>
   ```

## Ceph volumes

[Velero](<#velero>) covers PVCs. Ceph's replication survives a disk or node failing and nothing else. Almost every Application prunes (`kube-vip` is [the exception](<https://homelab.wlkr.ch/architecture/gitops/index.md#sync-policy>)), so removing a `PersistentVolumeClaim` from Git deletes the volume.

## Restoring

The commands follow upstream. Exercised ([evidence](<https://github.com/JanWelker/homelab/pull/2034#issuecomment-8228091659>)): an etcd download matched its upload digest and `etcdutl` restored it into a temporary directory in an isolated container. Unrun (\#2127): the listing, copy to each control plane and restore with the API server down, from a frozen snapshot with independently held keys.

### Database restore

Use [point-in-time restore](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#point-in-time-restore>) or rehearse [NAS volume recovery](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#nas-volume-rehearsal>).

### Velero restore

1. Choose a backup excluding Velero's namespace.

   ```bash
   velero -n backup backup get
   ```
2. Restore from it (`velero-sessions-*` for a `claude-*` namespace), scoped to what was lost; without `--include-namespaces` everything is restored, and existing objects are skipped, not overwritten. A PVC Argo CD already re-created empty is skipped with its data; step 3 shows it.

   ```bash
   velero -n backup restore create --from-backup velero-daily-<timestamp> \
     --include-namespaces my-app
   ```
3. Read the warnings and confirm one `Completed` `DataDownload` per restored volume.

   ```bash
   velero -n backup restore describe <restore-name>
   velero -n backup restore logs <restore-name>
   kubectl -n backup get datadownloads.velero.io
   ```

### OpenBao snapshot restore

Needs an initialised cluster and a [root token](<https://homelab.wlkr.ch/platform/openbao/index.md#generating-a-root-token>). `-force` loads a snapshot from a *different* cluster; afterwards its recovery shares and operator login apply, not the new cluster's. It opens only with the seal key it was taken under.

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
4. Replace the new share and operator files, which now authorise nothing, with the old ones; every later `make bao-*` reads them.

   ```bash
   mv <old openbao-init.json> output/credentials/openbao-init.json
   mv <old openbao-operator.json> output/credentials/openbao-operator.json
   ```

### etcd restore

Every member restores from the same snapshot, then the three static pods come back together. Flatcar ships no `etcdutl`; use the CronJob's image. Upstream: [Restoring an etcd cluster](<https://kubernetes.io/docs/tasks/administer-cluster/configure-upgrade-etcd/#restoring-an-etcd-cluster>).

1. From the deployment host, copy the newest snapshot in the [NAS bucket](<#nas-buckets>) `backup-etcd` to every control-plane node as `/var/lib/etcd-restore/snapshot.db`; nothing here needs the cluster. Use the [independently kept](<#nas-buckets>) recovery key and `S3_ENDPOINT` and `AWS_DEFAULT_REGION` from `payload/platform/backup/nas-credentials.yaml`, with path-style addressing. Keys are `etcd-<UTC timestamp>.db`. Compare the checksum with the upload log's and each node's copy.

   ```bash
   export AWS_ACCESS_KEY_ID=<recovery key id> AWS_SECRET_ACCESS_KEY=<recovery secret> AWS_DEFAULT_REGION=<region>
   export AWS_CONFIG_FILE=$(mktemp); printf '[default]\ns3 =\n    addressing_style = path\n' > "$AWS_CONFIG_FILE"
   aws --endpoint-url <S3_ENDPOINT> s3 ls s3://backup-etcd/ | awk '{print $4}' | LC_ALL=C sort | tail -n 1
   aws --endpoint-url <S3_ENDPOINT> s3 cp s3://backup-etcd/etcd-<timestamp>.db snapshot.db
   sha256sum snapshot.db
   scp snapshot.db core@<node>:/tmp/snapshot.db
   ssh core@<node> 'sudo mkdir -p /var/lib/etcd-restore && sudo install -m 0600 /tmp/snapshot.db /var/lib/etcd-restore/snapshot.db && sudo sha256sum /var/lib/etcd-restore/snapshot.db'
   ```

   Repeat the last two for every control-plane node; step 4 also checks the hash.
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
4. On every control-plane node, restore into a new data directory with the `--name`, `--initial-cluster` and `--initial-advertise-peer-urls` values from that node's `/etc/kubernetes/manifests/etcd.yaml`, and one new `--initial-cluster-token`, the same on every node, so a member that missed the restore cannot rejoin.

   ```bash
   sudo ctr -n k8s.io run --rm \
     --mount type=bind,src=/var/lib/etcd-restore,dst=/restore,options=rbind:rw \
     registry.k8s.io/etcd:<tag> etcd-restore \
     etcdutl snapshot restore /restore/snapshot.db --data-dir /restore/etcd \
       --name <node> --initial-cluster <name=https://ip:2380,...> \
       --initial-cluster-token <new-token> \
       --initial-advertise-peer-urls https://<node-ip>:2380
   ```
5. Swap the data directory in, keeping the old one's ownership.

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
2. Put the old `openbao-seal.key`, which the snapshot needs, into `output/credentials/` and move the old `openbao-init.json` and `openbao-operator.json` out: `make bao-init` refuses while either exists.
3. Provision the cluster per the [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md>) from step 1.
4. When every `ExternalSecret` is Degraded, `make bao-init`, then either restore the OpenBao snapshot as above, which puts the old files back, or re-enter the typed secrets with `make bao-secrets` and let the `PushSecret`s generate the rest anew, losing what the old keys encrypted, Velero's volume backups included.
5. Verify `nas` is Available and the original [repository password](<https://homelab.wlkr.ch/platform/velero/index.md#repository-password>) recovered, wait for Velero to discover backups, then [restore](<#velero-restore>).
