---
description: "Rebuild an isolated cluster from a TrueNAS snapshot before starting normal GitOps, or roll back a broken Argo CD root."
---

# Scratch Recovery

Use a fresh cluster on an isolated network with private DNS, separate disks
and a dedicated kubeconfig. The inventory and manifests reuse production
addresses and names. Verify that API, DNS, S3 and browser traffic reach only
scratch. Keep the NAS snapshot read-only and keep production credentials,
DNS updates and external integrations fenced off during the rehearsal.

## Bootstrap

1. Record the last known-good full Git SHAs of `homelab` and `homelab-apps`
   for the chosen NAS generation. Inventory the OpenBao snapshot, its keys
   and operator login, the complete Velero prefix (including Kopia), and all
   database base backups and WAL, including `authentik.db`. Record required
   claims, database names, PostgreSQL versions and recovery targets. Stop
   if a required archive is missing. An etcd restore is a separate path:
   its snapshot already contains live controllers and objects.
2. Follow [Quickstart](../quickstart.md#setup) through kubeconfig, then stop.
   Render just the recovery namespaces from Git so Pod Security admits CSI
   and Velero. Use the canonical Helm bootstrap from the platform SHA.
   Check the current context and API endpoint before every phase; ensure the
   Argo Application and ApplicationSet inventory across namespaces is empty.
   If the pinned bootstrap predates PriorityClass seeding, apply its
   `payload/platform/security/priority-classes.yaml` before the charts.
   Run from the pinned platform checkout. Set `RECOVERY_RENDERER` to the
   absolute path to `scripts/render-recovery.py` in a checkout that also
   contains the pinned commit.

    ```bash
    make check-context
    test "$(git rev-parse HEAD)" = "$PLATFORM_SHA" &&
      git diff --quiet "$PLATFORM_SHA" -- Makefile payload/ &&
      uv run python "$RECOVERY_RENDERER" "$PLATFORM_SHA" namespaces > recovery-namespaces.yaml &&
      kubectl apply -f recovery-namespaces.yaml &&
      make install-cilium install-argo
    kubectl get applications.argoproj.io,applicationsets.argoproj.io -A
    ```

3. Render each stage to a file before applying it. Install the admission
   fence first. Verify that a server-side dry run of the canonical root
   fails **with the recovery fence message** before applying the platform
   stage. The fence blocks the normal ApplicationSets, recovery Applications
   from another revision, and edits to their specs. Recovery Applications
   use their canonical names so normal GitOps can adopt them later.

    ```bash
    uv run python "$RECOVERY_RENDERER" "$PLATFORM_SHA" fence > recovery-fence.yaml &&
      kubectl apply -f recovery-fence.yaml
    kubectl create --dry-run=server -f payload/argocd/application.yaml
    uv run python "$RECOVERY_RENDERER" "$PLATFORM_SHA" platform > recovery-platform.yaml &&
      kubectl apply -f payload/platform/argocd-projects/projects.yaml &&
      kubectl apply -f recovery-platform.yaml
    ```

4. Wait for Ceph, CSI, the object bucket and OpenBao. Provision the Gateway's
   TLS Secrets privately and verify its S3 endpoint resolves to scratch
   from both the cluster and upload host. Run `make bao-init` using an empty
   scratch credentials directory, then follow
   [OpenBao snapshot restore](backups.md#openbao-snapshot-restore) with the
   old files kept separately. Confirm both secret stores authenticate and
   the snapshot contains the original Kopia and Authentik secrets. The
   recovery stage deliberately omits their generators.

    ```bash
    kubectl get storageclass rook-ceph-block
    kubectl -n backup get objectbucketclaim offsite-bucket
    kubectl get clustersecretstores
    ```

## Restore

1. Using the **scratch** claim owner's credentials and the path-style
   settings from [Restoring from the copy](backups.md#restoring-from-the-copy),
   upload each required prefix from the chosen snapshot below
   `s3://offsite/recovery-source/`. Include the entire `backup.velero/`
   prefix and every database prefix. Do not use `--delete`. Compare prefix
   inventories and sizes with the snapshot. Leave the ordinary writer
   prefixes empty. Provision scratch credentials with bucket List and
   prefix Get access for Velero and each database reader; give them no
   write/delete grants. Velero expects a `backup/recovery-s3` Secret with
   `cloud` containing the AWS shared credentials file. Use each database
   reader's key pair in its recovery ObjectStore.

    ```bash
    aws --endpoint-url https://s3.infra.k8s.wlkr.ch --region eu-central-1 \
      s3 sync "$NAS_COPY/<prefix>/" "s3://offsite/recovery-source/<prefix>/"
    ```

2. Install the repository `ExternalSecret` and wait for it to materialize
   the original Kopia password **before** starting Velero. Confirm the
   `recovery` location is Available and ReadOnly and that the Schedule list
   is empty. Check that the selected backup is `Completed`.

    ```bash
    uv run python "$RECOVERY_RENDERER" "$PLATFORM_SHA" repo-secret > recovery-secret.yaml &&
      kubectl apply -f recovery-secret.yaml &&
      kubectl -n backup wait --for=condition=Ready externalsecret/velero-repo-credentials --timeout=5m &&
      uv run python "$RECOVERY_RENDERER" "$PLATFORM_SHA" velero > recovery-velero.yaml &&
      kubectl apply -f recovery-velero.yaml
    velero -n backup backup-location get
    kubectl -n backup get schedules.velero.io
    ```

3. Inspect the backup resource list and restore ordinary PVCs by namespace.
   Confirm every target claim is absent before submitting. For a namespace
   with mixed ordinary and CNPG claims, append `--selector` or
   `--or-selector` matching only the ordinary PVCs' backed-up labels;
   stop if you cannot select them unambiguously. Use the sessions backup for
   agent volumes. Leave database PVCs to CNPG and OpenBao's data to its
   Raft restore.

    ```bash
    velero -n backup restore create "$RESTORE" --from-backup "$BACKUP" \
      --include-namespaces "$NAMESPACE" --include-resources persistentvolumeclaims
    velero -n backup restore describe "$RESTORE" --details
    kubectl -n backup get datadownloads -l "velero.io/restore-name=$RESTORE"
    ```

    Require a Completed download and Bound claim for each expected volume,
    with no skipped target claims. Mount a restored claim in a temporary
    read-only verification pod and check a known file before going on.

4. For each database, create its namespace and a temporary read-only
   `ObjectStore`, copied from its pinned `backup.yaml`. Remove retention,
   set `endpointURL` to `https://s3.infra.k8s.wlkr.ch` on the scratch Gateway,
   change the destination to `s3://offsite/recovery-source/<namespace>.db/`,
   and reference the scratch reader Secret. Use the original `serverName`
   and a target inside the [archive window](../platform/cloudnative-pg.md#point-in-time-restore).
   Apply the pinned `Cluster` manifest at its original name with
   `spec.bootstrap.initdb` **replaced** by the recovery stanza below. Copy
   the original database and owner from `initdb` if set. Use
   `externalClusters` for the source; remove the normal WAL archiver
   `spec.plugins` entry and hold the `ScheduledBackup`. Ensure the selected
   database has no pre-existing Cluster or PVCs before applying.

    ```yaml
    bootstrap:
      recovery:
        source: origin
        database: <original database>
        owner: <original owner>
        recoveryTarget:
          targetTime: "<chosen UTC timestamp>"
    externalClusters:
      - name: origin
        plugin:
          name: barman-cloud.cloudnative-pg.io
          parameters:
            barmanObjectName: <temporary ObjectStore>
            serverName: <original archive server name>
    ```

    Wait for the Cluster and replicas to be Healthy. Check known records,
    including an existing Authentik identity. If a restore fails, leave its
    consumer held and diagnose the archive; do not fall back to `initdb`.

5. Start only Authentik after its database and the volume restores pass.
   Check the external Secret is Ready and use an existing account in the
   scratch browser to verify identity and credentials. Keep outbound
   webhooks, mail and production integrations blocked.

    ```bash
    uv run python "$RECOVERY_RENDERER" "$PLATFORM_SHA" identity > recovery-identity.yaml &&
      kubectl apply -f recovery-identity.yaml
    ```

## Handover

1. Compare the pinned manifests with both repositories' current default
   branch tips. Hold merges during promotion and verify both tips
   explicitly. Check the inventory: each expected claim and recovered
   Cluster exists under the name Git expects; no normal app or generator
   exists yet. Verify server-side dry runs of the normal CNPG updates against
   the recovered Clusters. Replace the recovery bootstrap and source stanzas
   **in place** before GitOps adopts them if needed to avoid merging two
   bootstrap methods. Never delete or replace a recovered Cluster or claim.
   Confirm the canonical WAL destinations are in scratch and the new
   writer prefixes are empty. Plan any separately restored workload
   Secrets before consumers start.
2. Once file, database and identity checks pass, remove the binding and
   policy and use the normal bootstrap handover. Use the reviewed platform
   checkout, and leave the staged copy in place through verification.

    ```bash
    kubectl delete validatingadmissionpolicybinding homelab-recovery &&
      kubectl delete validatingadmissionpolicy homelab-recovery &&
      make bootstrap-apps
    ```

3. Verify generated Application inventory/ownership, both resolved Git
   revisions, mounted volumes and consumer health. Confirm WAL and a new
   base backup for every database, a new Velero backup and an independent
   off-cluster copy before retiring temporary readers. Keep production DNS
   and NAS pull unchanged in a rehearsal. Record elapsed recovery time,
   newest recovered timestamp per source and missing data.

## Root rollback

Use this on an existing installation when the merged Git revert cannot
converge. It pauses GitOps, not database or application writes. A scratch
data restore uses the preceding procedure instead.

1. With the deployment kubeconfig, record the Application, ApplicationSet
   and live workload inventory and current controller replica counts.
   Stop the Application controller, ApplicationSet controller and API
   server. Wait until all three have no Pods (including terminating ones).
   Stop any other automation that writes these resources and inspect
   already-started sync hook Jobs; GitOps scale-down does not stop them.

    ```bash
    kubectl -n argocd scale statefulset/argocd-application-controller --replicas=0
    kubectl -n argocd scale deployment/{argocd-applicationset-controller,argocd-server} --replicas=0
    kubectl -n argocd get pods
    ```

2. While stopped, clear each pending `.operation` and stale non-terminal
   `.status.operationState` (including retry backoff). Keep the history.
   Verify no pending or running operation remains before restarting a
   controller. Inspect each interrupted sync for partially applied resources.

    ```bash
    kubectl -n argocd get applications -o json |
      jq -r '.items[] | select(.operation or
        (.status.operationState.phase | IN("Running", "Terminating"))) | .metadata.name' |
      while read -r app; do
        kubectl -n argocd patch application "$app" --type=merge \
          -p '{"operation":null,"status":{"operationState":null}}' || exit
      done
    ```

3. From the known-good `homelab` checkout, reinstall its chart and values
   with all three writers still stopped; take the chart version from its
   root Application. Apply the matching generators with the controllers
   stopped; leave existing Applications in place. Check that all three
   controllers remain off across several normal polling intervals and
   that no bad operation resumes.

    ```bash
    ARGO_VERSION=$(awk '/chart: argo-cd/{f=1} f&&/targetRevision:/{print $2; exit}' \
      payload/argocd/application.yaml)
    test -n "$ARGO_VERSION" && git diff --quiet HEAD -- payload/ &&
      helm upgrade --install argocd argo-cd --repo https://argoproj.github.io/argo-helm \
        --namespace argocd --version "$ARGO_VERSION" --values payload/argocd/values.yaml \
        --set controller.replicas=0,applicationSet.replicas=0,server.replicas=0 --wait &&
      kubectl apply -f payload/argocd/applicationset-platform.yaml \
        -f payload/workloads/applicationset.yaml
    ```

4. Verify the corrected commits are served at both repositories' default
   branch tips and review their generated Application names/specs against
   the live inventory. Before reconciling a generator that drops an
   Application, strip that Application's resource finalizer and verify the
   resources have an owner or will be retained; do not delete either set.
   With the Application controller still stopped, apply the corrected
   AppProjects, root and **both** corrected generators. Start only the
   ApplicationSet controller at the known-good chart's replica count.
   Confirm generated specs match the reviewed Git inventory, including
   the `argocd` owner reference, and verify there are no queued operations.

    ```bash
    kubectl apply -f payload/platform/argocd-projects/projects.yaml \
      -f payload/argocd/application.yaml \
      -f payload/argocd/applicationset-platform.yaml \
      -f payload/workloads/applicationset.yaml
    kubectl -n argocd get applications,applicationsets
    ```

5. Restore the three controller replica settings with `make install-argo`
   from the corrected checkout. Check the root's resolved values and
   generator revisions, generated Applications and healthy sync; confirm the
   bad revision did not return. In a disposable rehearsal, edit a harmless
   tracked object and see normal self-heal restore its Git value.
