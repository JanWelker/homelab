---
description: "The self-managing ArgoCD Application, the two ApplicationSets, the sync policy every Application shares, and why workloads live in their own repository."
---

# GitOps Strategy

ArgoCD reconciles the cluster to Git.

## Structure

```mermaid
flowchart LR
    subgraph "Bootstrap (once, by hand)"
        PJ[payload/platform/argocd-projects/projects.yaml]
        AA[payload/argocd/application.yaml]
    end

    AA --> AR[Application argocd]
    AS --> |"payload/argocd/application.yaml"| AR
    AR --> |"argo-cd chart + values.yaml"| SELF[ArgoCD itself]
    AR --> |"payload/argocd/applicationset-platform.yaml"| AS[ApplicationSet platform]
    AS --> |"payload/platform/*/application.yaml"| INFRA[Every component]
    AS --> |"payload/workloads/application.yaml"| WA[Application workloads]
    WA --> |"payload/workloads/applicationset.yaml"| APPS[ApplicationSet apps]
    APPS --> |"homelab-apps: */application.yaml"| WL[Every workload]
```

The bootstrap `argocd` Application syncs its chart and the `platform`
ApplicationSet, which then adopts it. See [ArgoCD](../platform/argocd.md)
for chart values and recovery.

Everything else is a component directory with one `application.yaml`,
including ArgoCD's own supporting resources:

| Application | Holds |
| --- | --- |
| `argocd-projects` | the `apps`, `sessions`, `infra` and `system` AppProjects, and a locked `default` so an Application naming no project can do nothing |
| `argocd-config` | the `ExternalSecret` for ArgoCD's OIDC client, and its Grafana dashboard; the routes are the chart's, in `payload/argocd/values.yaml` |

Bootstrap seeds [AppProjects](https://github.com/JanWelker/homelab/blob/main/payload/platform/argocd-projects/projects.yaml)
before `argocd` references `system`; `argocd-projects` adopts them. Repair
a broken project with `kubectl apply`.

Each `application.yaml` is a complete Application: the generator copies its
labels, annotations, finalizers and `spec` unchanged.

## Sync policy

Every Application, generated or not, carries the same `syncPolicy`: automated
sync with `prune` and `selfHeal`, and a `retry` block:

- **Changes arrive by polling.** The [intervals](../platform/argocd.md#configuration)
  cover commits and drift on the private ArgoCD instance.
- **Failed syncs retry.** Once retries run out, change the revision or sync
  by hand:

    ```bash
    argocd app sync <application>
    ```

- **Generated specs revert live edits.** See
  [Rolling back a bad sync](../operations/troubleshooting.md#rolling-back-a-bad-sync).
- **`kube-vip` disables pruning** to keep the API VIP. Retained resources use
  `Prune=false,Delete=false`: pruning and Application deletion are separate.
  The Rook cluster chart lacks per-resource options for its pool and store,
  so its Application requires prune confirmation and disables cascade deletion
  of all its resources.

### Retiring platform Applications

`platform` uses `create-update`: a missing identity stays live. Kubernetes can
still garbage-collect Applications if their ApplicationSet is deleted; orphan
its children for a set replacement. Critical owners omit the Argo CD resources
finalizer. Before changing identities, verify the controller rollout and check
live finalizers (including `/foreground` or `/background` variants):

```bash
kubectl -n argocd get applications \
  -o custom-columns=NAME:.metadata.name,FINALIZERS:.metadata.finalizers,DELETING:.metadata.deletionTimestamp
```

1. Review dependents, backups and retention before removing an identity from
   generation. Keep its resource manifests during a handoff.
2. For a rename, suspend automated sync on the excluded Application before
   adding the new identity. Verify adoption and data before retiring the old one.
3. Delete the excluded Application with `argocd app delete <name> --cascade=false`.
   Retire its resources separately. Delete a namespace only after its contents
   are accounted for: namespace deletion bypasses ArgoCD protection and RBD
   can delete backing volumes with their claims.

## Bootstrap convergence

Both bootstrap Helm targets seed the [PriorityClasses](https://github.com/JanWelker/homelab/blob/main/payload/platform/security/priority-classes.yaml)
before pod admission; `security` adopts the same definitions. The ApplicationSet
then generates Applications concurrently. Missing kinds retry; resources
that apply wait for readiness. See [Rollout order](../platform/index.md#rollout-order).

| While it is missing | The dependent Application | Resolves when |
| --- | --- | --- |
| A CRD (`ServiceMonitor`, `HTTPRoute`, `ExternalSecret`, a Rook or CNPG kind) | fails its sync and retries | the chart shipping the CRD has synced |
| A `StorageClass` | is Progressing, its pods Pending | `rook-ceph-cluster` reports Ready |
| A working `ClusterSecretStore` | is Degraded on every `ExternalSecret` | OpenBao is unsealed and holds the key |
| A Gateway to attach to | is Progressing on every `HTTPRoute` | `gateway-api` holds its certificates |

Two placement rules keep this convergence short. **A resource lives with what
it needs, not with what it configures:** the `ClusterSecretStore` is in
`openbao`, not `external-secrets`, and cert-manager's issuers and certificates
are their own `certificates` Application, so the controllers report Healthy on
their own and the resources that wait for OpenBao are the ones that say so.
**A resource that fails to apply for longer than the retry budget belongs
elsewhere:** the budget covers a chart arriving minutes late, not a human.

### Bootstrap pauses at OpenBao

A fresh cluster looks stuck at OpenBao by design. OpenBao's pods report Ready
while sealed, but its `ClusterSecretStore`, and every `ExternalSecret`, stays
Degraded until OpenBao is initialised, unsealed and has the Kubernetes auth
role. `make bao-init`
clears that, and `make bao-unseal` after every later restart;
`certificates` then waits for `make bao-secrets` to write the Route53
credentials, and the Gateways for the certificates. Nothing fails: every one of
those resources applied cleanly and is waiting on status.

## Workloads live in a second repository

The applications the cluster exists to run are in
[`JanWelker/homelab-apps`](https://github.com/JanWelker/homelab-apps), one
directory per application; the `apps` ApplicationSet generates an Application
from each `*/application.yaml` there. The split keeps a platform change with a
cluster-wide blast radius apart from a workload change with a one-app one.

Workloads reference the platform: the `apps-gateway`, the `rook-ceph-block`
StorageClass, the `openbao` `ClusterSecretStore`, the CloudNativePG operator.
The platform names the workloads repository in the `apps` ApplicationSet and
the `apps` project, and single workloads wherever it grants them something. A
fork with other workloads edits these, in `payload/platform/` or `scripts/`;
`git grep <namespace>` finds the rest:

| File | Names |
| --- | --- |
| `openbao/cluster-secret-store.yaml`, `scripts/bao-policies.sh` | secret readers |
| `authentik/` blueprints, secrets, `referencegrant.yaml` | login clients, proxied hostnames |
| `gateway-api/gateways.yaml`, `security/admission-policies.yaml` | `infra-gateway` namespaces, reserved hostnames |
| `security/` pod security, network policies, agent RBAC | labels, flows, agent access |
| `scripts/bao-secrets.sh` | typed secrets |

### What the split costs

- **Two repositories to clone**, and a change that spans both is two pull
  requests that cannot merge atomically; merge the platform half first.
- **A workload can reference a missing platform resource**; nothing catches
  it before the sync.

### Workloads sync alongside the platform

The `apps` ApplicationSet ships inside the `workloads` Application, which the
`platform` ApplicationSet generates like any component, from a second
generator path beside the `payload/platform/` glob.

On a fresh cluster the workloads therefore start syncing before the platform
under them is Healthy and [converge the same way](#bootstrap-convergence).
Ordering *within* a workload uses resource-level sync waves — the CloudNativePG
`Cluster` is in an earlier wave, and ArgoCD's built-in health check for
`postgresql.cnpg.io/Cluster` waits for it before applying the application.

## Moving a resource to another Application

Moving a manifest between owners can prune it before the new Application
adopts it. Review dependencies first and use two merges:

1. Add these annotations in place, preserving existing sync options, and sync:

    ```yaml
    annotations:
      argocd.argoproj.io/sync-options: Prune=false
      argocd.argoproj.io/compare-options: IgnoreExtraneous
    ```

    Both are read off the live object: one blocks pruning and the other
    keeps the old Application Synced.
2. Move the file with the annotations and verify that tracking follows it.
   Hard-refresh the old owner if a cached manifest causes `SharedResourceWarning`.

Remove temporary annotations after the second sync; keep retention options.

## Version pins

Each chart version is pinned once, in the `application.yaml` that owns the
component, or in the `kustomization.yaml` beside it for a chart that needs a
post-render, which Argo CD's Helm source cannot do: Kustomize's `helmCharts`
renders it, enabled by `kustomize.buildOptions` in `argocd-cm`. The
node-level versions (Flatcar, Kubernetes, syslinux) are pinned once in
`ansible/inventory.yaml`. The `Makefile` reads `targetRevision` for
`make install-cilium` and `make install-argo`, so bootstrap installs what
ArgoCD then reconciles. kube-vip is the one double pin: `kube_vip_version` in the
inventory for the bootstrap static pod, and the image in
`payload/platform/kube-vip/daemonset.yaml` for what runs after the first sync.
Renovate tracks all of them; its automerge policy is in
[Maintenance](../development/maintenance.md).
