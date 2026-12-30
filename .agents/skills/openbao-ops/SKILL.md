---
name: openbao-ops
description: Diagnose sealed or uninitialised OpenBao, unhealthy External Secrets stores, failed secret sync or certificate recovery. Use for changes to KV paths, ESO policies, generated secrets or the seal key.
---

# OpenBao and External Secrets

Read `docs/platform/openbao.md` and `docs/platform/external-secrets.md`.
Only the operator handles shares, credentials, secret values, bootstrap and
recovery. Use readiness conditions and metadata, never Secret contents.

## Locate the first failure

```bash
kubectl -n openbao get pods -l app.kubernetes.io/name=openbao -L openbao-sealed
kubectl get clustersecretstore
kubectl get externalsecret -A
kubectl get pushsecret -A
```

1. Pod Ready does not imply unsealed. A replica unseals itself within seconds
   of starting; for one that stays sealed, or waits in `ContainerCreating`
   for the `openbao-seal` Secret, match the symptom in
   `docs/platform/openbao.md#a-sealed-replica`. Never read that Secret.
   Expect one active and the others standby. A single uninitialised replica
   may not have joined Raft; do not initialise a second cluster.
2. Check **every** store's Ready condition. For failed consumers inspect
   conditions, target namespace, store, role and path. Test Ready explicitly:
   `SecretSyncedError` also contains `SecretSynced`.
3. If values have just been written, wait for ESO's refresh interval. A
   `force-sync` annotation is a write: the operator can request a refresh per
   the ESO runbook. Then allow cert-manager its issuer retry.

## Operator handoff

| When | Action |
| --- | --- |
| Fresh cluster | `make bao-init` per the bootstrap runbook |
| Seal key Secret missing or wrong | Restore `openbao-seal.key` from the password manager, then `make bao-init` |
| Storage still on the Shamir seal | `make bao-seal-migrate`, per the migration runbook |
| Policy script or workload allowlist changed | `make bao-policies` after merge |
| Externally supplied value | `make bao-secrets` at the prompts; check whether an existing path was skipped |

Audit devices and the seal stanza are configured in Git. `OnDelete` leaves
new config pending until an operator restarts each pod. State this in the PR and
resume verification after the operator confirms.

## Add a consumer

1. Follow `docs/platform/external-secrets.md#adding-a-secret`. Give each
   purpose its own leaf; a KV write replaces the whole path. Keep generated
   and typed fields separate. Random values use `Password` and `PushSecret`
   with `IfNotExists`; external values use the operator's hidden prompts.
2. Put platform namespaces on `openbao`. For a workload, merge its namespace
   into the `openbao-apps` list and the required policy changes in `homelab`
   first. Wait for policy application. The workload ships the store's
   ServiceAccount and `ExternalSecret` in `homelab-apps`.
3. Check PushSecret ownership before treating a conflict as an auth problem.
   For a 403, compare the live policy rollout with the declared permissions.

Report replica and store readiness, affected consumers, and the next operator
step. Exclude secret payloads and credential files.
