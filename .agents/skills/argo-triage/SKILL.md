---
name: argo-triage
description: Diagnose a Degraded, Missing, OutOfSync or stuck Argo CD Application, a broken platform component or a single firing alert. Use to verify a sync or rollout after a merge. For notification history use alert-review.
---

# Argo CD triage

Read `docs/architecture/gitops.md`. Use read-only access to the intended
cluster. The Application CR works without a separate Argo CD login.

## Start with the Application

```bash
kubectl -n argocd get applications
kubectl -n argocd get application "$app" -o json | jq '.status |
  {sync,health,conditions,message:.operationState.message,
   resources:[.resources[]? | select(.status=="OutOfSync" or
   (.health.status != null and .health.status!="Healthy"))]}'
```

| Symptom | Check next |
| --- | --- |
| Comparison or sync failure | Read conditions and failed operation results. Distinguish a render error from missing CRDs, admission refusal or immutable fields. |
| Synced but Degraded or Progressing | Find the unhealthy child, its events and the failing pod, Job, image pull or PVC. |
| Missing or unexpected pruning | Check ownership and live sync annotations before moving a resource. `kube-vip` is the prune exception. |
| Exhausted retries | Confirm the dependency now exists and the failed revision is still desired. Only then ask the operator for a single retry. |

For an alert, locate the rule by name or a phrase with `git grep` under
`payload/` (including component-local rules and `logging/loki-rules.yaml`).
Replay its expression for the identity and time window. Match events to the
actual Job schedule and inspect that Job's result. In audit logs distinguish
the client, verb, affected object and refusal reason. Share redacted summaries.

## Follow dependencies

- Several unrelated failures: check `kubectl get clustersecretstore`,
  `kubectl get externalsecret -A` and `kubectl get certificate -A`. Inspect
  Ready conditions; substring exclusion of `SecretSynced` also hides
  `SecretSyncedError`. Use `openbao-ops` for replica health and recovery.
- A single workload: inspect namespace events in timestamp order and previous
  container logs. For an immutable StatefulSet change, compare `serviceName`,
  selectors and claim templates; plan PVC adoption before replacement.
- A pending claim: read its events and CSI status. A Ceph `HEALTH_WARN` alone
  does not prove provisioning is blocked. See `docs/platform/rook-ceph.md`.
- Velero `PartiallyFailed`: check `backups.velero.io`, repositories and
  DataUploads (`backup-ops`). RGW requests use `/offsite/backup.velero/`.
- Missing logs: verify Alloy targets and the `job` label before changing Loki.
  For connectivity, correlate Hubble `DROPPED` vs `AUDIT` with the observed
  request; HTTP policy refusals can return 403 even under audit.
- Repeated Secret diffs or checksum restarts: check whether the chart generates
  a new value at render time. Prefer a declared `existingSecret` through ESO.

## Fix and verify

Change the owning repository, one cause per PR. Include any operator action
(restart, `make bao-*`) in the PR body. Avoid live fixes to managed resources.
After merge, watch the Application and the failing resource for a bounded time:

```bash
kubectl -n argocd get application "$app" --watch --request-timeout=3m \
  -o 'custom-columns=SYNC:.status.sync.status,HEALTH:.status.health.status,REV:.status.sync.revision,REVS:.status.sync.revisions'
```

Match the Git source's revision to the merge, including multi-source apps.
For a new HTTPRoute require Accepted, resolved references and published DNS
before merging a dependent client. Report the revision, health, original
symptom and remaining blocker. A watch timeout is not proof of convergence.
