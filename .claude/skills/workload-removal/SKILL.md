---
name: workload-removal
description: Remove an application from the cluster with its data, its platform wiring and its backups, so nothing is orphaned and nothing is left behind. Use when the user says "remove homeassistant from my cluster", "drop X", "uninstall X", "we don't need X anymore", "delete X and its data", "drop the absent blueprint entries too", "drop the tetragon exceptions for X too", or "delete leftovers from the cluster, i dont need anything". Covers the three merges in order, the stacked-PR handling, which platform pieces name an application, the backups nothing prunes, and the check after each sync.
---

# workload-removal

The procedure is
[Conventions → Removing an application](https://homelab-apps.wlkr.ch/conventions/#removing-an-application)
in homelab-apps; this skill is how to run it without the detours. Removal
deletes data: when the user did not say whether to keep it, ask once before
the first push.

## 1. Inventory

Grep both repositories before writing anything, for the namespace, the
hostname and the display name (`home.\?assistant`, not only the slug):

```bash
grep -rni '<app>\|<hostname>' --exclude-dir={.git,.venv,output,site,.claude} ~/Dev/wlkr.ch/homelab ~/Dev/wlkr.ch/homelab-apps
```

Platform hits are usually: `payload/platform/authentik/blueprints.yaml`
(provider, application, binding, outpost list), `referencegrant.yaml`,
`security/network-policies/authentik.yaml` (outpost egress),
`tetragon/tracingpolicies.yaml` exceptions, Trivy ignores, OpenBao paths in
`scripts/bao-secrets.sh`, and docs that name it as an example.

## 2. Exceptions written for the app

An exception added for the app (Tetragon `NotPrefix`, `NotDAddr`, a Trivy
ignore) goes too, but prove nothing else needs it first: Tetragon still logs
every `process_exec` even where a kprobe selector excludes it, so group the
matching execs by namespace in Loki over seven days.

```bash
kubectl -n logging port-forward svc/loki 13100:3100 &
curl -sG http://127.0.0.1:13100/loki/api/v1/query --data-urlencode \
  'query=sum by (ns) (count_over_time({namespace="kube-system", container="export-stdout"} |~ "<path>" | json ns="process_exec.process.pod.namespace" [7d]))'
```

An exception whose events are hidden in the kernel (a DNS destination) cannot
be measured this way; reason from the config (`bpf-lb-sock` off means pod DNS
leaves addressed to the ClusterIP) and say the residual risk is an alert.

## 3. PRs and merge order

1. apps: cascade (finalizer, Namespace without `Prune=false`).
2. apps: delete the directory, stacked on 1.
3. homelab: platform side, merged after 2 has synced.
4. homelab: drop the `state: absent` entries once `ak shell` shows the
   objects gone (any older absent entries can go in the same PR).

Pitfalls met on the way:

- `gh pr merge` without `--auto` refuses while checks run; use
  `--squash --auto`, then poll `gh pr view --json state` with stderr to
  `/dev/null` (every gh call prints a multi-line `gh event listen` hint).
- After 1 is squash-merged, retarget 2 to `main` before anything deletes the
  base branch, then `git rebase --onto origin/main <old cascade commit>` and
  `--force-with-lease`. Never `--delete-branch` under a stack.
- CodeQL flags `"<…argoproj.io>" in list` in a test as URL sanitizing; compare
  with `==` inside `any()`.

## 4. Checks after each sync

| After | Check |
| --- | --- |
| Cascade | `kubectl get app -n argocd <app> -o jsonpath='{.metadata.finalizers}'` lists the finalizer; the Namespace has no `sync-options` annotation |
| Delete | Application and Namespace NotFound; no PV, `CephObjectStoreUser`, `HTTPRoute` or CNP left with the name |
| Platform | `argocd` Applications Synced/Healthy at the merge commit (multi-source apps report it in `.status.sync.revisions`); live `ReferenceGrant` and `TracingPolicy` no longer name it; `ak shell` counts 0 and no `BlueprintInstance` is unsuccessful |

## 5. Leftovers

Backups are backup-ops's: the `offsite/<app>.db/` prefix and Velero's Kopia
data, deleted with the bucket owner's keys. Tokens the app issued to phones or
integrations are the user's to revoke; say so in the report.
