---
description: "Verify a complete nightly backup generation against a protected NAS snapshot."
---

# Backup Verification

A generation is one completed run of each Velero schedule, its expected
volume uploads, one completed base backup per database with the WAL needed
through that backup's end, and both completed snapshot jobs. These have
different recovery points. The verifier reports the **oldest source start**
as a conservative freshness bound; it does not report a shared recovery point.

## Capture

1. Set the generation's UTC start to the beginning of the intended nightly
   window. From the source, inventory the PVCs in each schedule's scope
   (record intentional exclusions) and every database that needs recovery,
   including platform databases. Derive this coverage independently of the
   backup results so an omitted volume or database cannot disappear from both
   lists. Wait for the selected runs, past their nominal times if needed.
2. Capture matching source objects and an independent, complete inventory of
   keys and byte sizes. Include each selected Velero backup directory, every
   object in the referenced Kopia repositories, each selected Barman base directory and
   its required WAL and timeline history, and the exact artifacts uploaded by
   the two successful Jobs. Keep a copy of the inventory outside the dataset.
   Compare the listed keys to the downloaded source tree; do not generate
   the list by walking that tree.
3. Use a source snapshot or an equivalent frozen capture. With mutable
   storage, the operator must exclude overlapping writes and retention
   (including Kopia maintenance) for the selected keys until capture
   finishes, or pin and retrieve exact versions from one consistent capture.
   Include only closed WAL segments; new WAL outside the chosen range can
   continue to arrive. A listing repeated against a changing Kopia repository
   does not establish consistency. If there is no way to freeze or pin a
   complete capture, leave the candidate unverified.
4. Preserve the previous verified ZFS snapshot independently of rolling
   pulls and retention. Transfer the frozen object set to a candidate
   dataset and snapshot it after the transfer completes. Verify from that
   mounted read-only snapshot (or an exact read-only view of its selected
   keys), never the active dataset. Use the same relative paths in the
   source and NAS views. A mount with objects from later runs is not the
   selected generation.

This works with a Ceph pull or direct NAS buckets: use one logical directory
per bucket/prefix with the same mapping on each side. While Barman remains
cluster-local, include a separate copy of its archives to qualify a full
generation. A Velero copy of database PVCs uses a different recovery procedure.

## Evidence

Prepare `evidence.json` outside the object tree. Paths are relative to the
object-tree root; `inventory.json` maps these paths to integer byte sizes
from the complete source listing (S3 `Key` and `Size`). Use exact names and
timestamps from the read-only source evidence:

| Field | Value |
| --- | --- |
| `version`, `window_start` | `1` and an ISO 8601 datetime with offset |
| `velero_prefix` | Directory above `backups/` and `kopia/`, e.g. `backup.velero` |
| `velero` | `{"velero-daily":"<backup-name>","velero-sessions":"<backup-name>"}` |
| `expected_pvcs` | Same schedule keys, each mapped to its expected `["namespace/pvc", ...]`; use `[]` for sessions only if there are no session claims to copy |
| `expected_databases` | All expected database identities, e.g. `["authentik/authentik", ...]` |
| `databases` | One entry per database identity: `{"id":"<Barman-base-id>","server_path":"<prefix>/<server-name>"}`; use `backup.info` for the WAL boundaries |
| `snapshots` | Keys `etcd` and `openbao`, each with `{"key":"<uploaded-path>","job":{...}}`; keep `metadata.name`, `metadata.namespace`, `metadata.ownerReferences`, and `status` from the completed scheduled Job; match the key from its upload log |

Velero PVC-to-DataUpload references and snapshot IDs are read from the
resource archive that a restore will use. The verifier also checks every
recorded object's size and SHA-256, the etcd checksum trailer, OpenBao's
internal `SHA256SUMS`, and the continuous Barman WAL range in `backup.info`.
It handles full gzip Barman backups without extra tablespaces, with WAL
through the end of the base backup on one timeline. It does not claim PITR
beyond that boundary, decrypt OpenBao or Kopia, or prove their logical
recoverability.

## Verify and accept

1. On the trusted source-capture host, record the manifest:

    ```bash
    python3.14 scripts/verify-backup-generation.py record \
      --inventory inventory.json --evidence evidence.json /mnt/frozen-source > candidate.json
    ```

2. Protect the manifest separately from the object copy. On the NAS or an
   independent host with the candidate snapshot mounted read-only, set
   `SNAPSHOT_UTC` from ZFS and `REQUIRED_SINCE_UTC` from the freshness policy:

    ```bash
    python3.14 scripts/verify-backup-generation.py verify --manifest candidate.json \
      --snapshot-time "$SNAPSHOT_UTC" --not-before "$REQUIRED_SINCE_UTC" \
      /mnt/candidate-snapshot
    ```

3. Only on exit 0, retain the verified snapshot and publish stdout
   (`YYYY-MM-DDTHH:MM:SSZ` plus newline) as the freshness value, atomically
   and without moving an existing value backward. On failure, stdout is
   empty and stderr explains the rejection. Keep the previous snapshot and
   value; retry against a new snapshot when the candidate is complete. An
   independent monitor must alert on a missing or stale value even when the
   cluster or verifier is down.

## Recovery rehearsal

Use a clone of the verified snapshot and a scratch cluster with consumers
and backup writers held. Restore a known file using a Velero PVC restore
and compare its checksum; restore a database using
[the Barman archive](../platform/cloudnative-pg.md#point-in-time-restore)
and check a known committed record at the recovered point. Record the
snapshot ID, backup IDs, WAL endpoints, observed file and database recovery
points, and elapsed restore time. Keep the verified snapshot read-only.

For the NAS transport migration in [#2034](https://github.com/JanWelker/homelab/pull/2034),
keep the existing recovery access until the new path passes a restore.
For any pull kept during migration, verify list/get and denied put/delete
with a dedicated read-only principal. Keep the recovery copy's encryption
keys and retention independent of writer access. If the bucket-policy
reconciler stays, exercise its read and update paths with dummy credentials
and verify authorization is absent from process arguments and exported
telemetry. Before changing the Velero node-agent identity, check the rendered
bindings and repeat the scheduled CSI upload and isolated object/PVC restore.
