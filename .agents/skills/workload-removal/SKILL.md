---
name: workload-removal
description: Retire a homelab application across both repositories. Use for uninstalling a workload, removing platform dependencies and checking orphaned data, backups or Authentik entries after deletion.
---

# Workload removal

Read `homelab-apps/docs/conventions.md#removing-an-application` and the
application page. This procedure is for ordinary workloads; agent sessions
have a separate lifecycle in `docs/claude-agents.md` in that repository.
Establish what data and backups to retain before the cascade. Resolve
ambiguity with the owner and verify any required export first.

## Inventory

From the platform root, locate both checkouts and search tracked files.
Set `pattern` to a regex covering the slug, namespace, hostname, display
name and any aliases:

```bash
git grep -niE -- "${pattern:?set the workload pattern}"
git -C "${HOMELAB_APPS:-../homelab-apps}" grep -niE -- "${pattern:?}"
```

Check Authentik's workload blueprint, provider, bindings, outpost list and
credential mounts; ReferenceGrants, routes, network policy, OpenBao paths,
store allowlists, backup policies, Renovate rules, tests and docs. For a
shared Tetragon or Trivy exception prove other workloads no longer need it
before removal. Empty logs alone are inconclusive: Tetragon excludes some
exec events (`docs/platform/tetragon.md`).

## Three merges, each verified before the next

1. **Applications: enable cascade.** Add the resources finalizer and remove
   `Prune=false` from the Namespace as in the conventions. Wait until both
   changes are present on the live objects. Deleting the directory first
   orphans the resources.
2. **Applications: remove the directory and registrations.** Include the
   page, index, navigation, LLM export and Renovate entries. Wait for both
   Application and Namespace to be NotFound. Check PVs, object-store users,
   HTTPRoutes and policies for leftovers. A permissions error is not absence.
3. **Platform: remove dependencies.** Mark the Authentik objects `state: absent`,
   remove dependent references and scoped exceptions, and update the
   `openbao-apps` list. Have the operator run `make bao-policies` for the
   changed list or roles. Confirm Synced and Healthy at the right revision,
   including `.status.sync.revisions` for multi-source Applications.

Only drop `state: absent` entries in a follow-up after the operator verifies
the objects are gone and the blueprint succeeded. Report retained data and
external tokens the owner needs to revoke. Use `backup-ops` for explicitly
requested backup deletion; it is separate from namespace removal.
