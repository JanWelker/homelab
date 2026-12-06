---
description: "The self-managing ArgoCD Application, the two ApplicationSets, the sync policy every Application shares, and why workloads live in their own repository."
---

# GitOps Strategy

ArgoCD manages the cluster state declaratively: if it is not in Git, it is not
in the cluster, and if you put it there anyway the next reconcile puts it back.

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

`argocd` is applied by hand once, at bootstrap, and the `platform`
ApplicationSet it deploys then adopts it from `payload/argocd/application.yaml`,
so a merged chart bump reaches the cluster like any other. It syncs the chart
that runs ArgoCD and, through a second source, the `platform` ApplicationSet,
so changes to the generator arrive through Git. Its chart values and the
recovery commands are in [Platform &rarr; ArgoCD](../platform/argocd.md).

Everything else is a component directory with one `application.yaml`,
including ArgoCD's own supporting resources:

| Application | Holds |
| --- | --- |
| `argocd-projects` | the `apps`, `sessions`, `infra` and `system` AppProjects, and a locked `default` so an Application naming no project can do nothing |
| `argocd-config` | the `ExternalSecret` for ArgoCD's OIDC client, and its Grafana dashboard; the routes are the chart's, in `payload/argocd/values.yaml` |

An Application naming a project that does not exist is rejected, so
`payload/platform/argocd-projects/projects.yaml` is applied once at bootstrap,
ahead of the `argocd` Application that names `system`, and `argocd-projects`
adopts it on its first sync. A broken project definition is fixed with
`kubectl apply`, not a sync.

Each `application.yaml` is a complete Application: the generator copies its
labels, annotations, finalizers and `spec` unchanged.

## Sync policy

Every Application, generated or not, carries the same `syncPolicy`: automated
sync with `prune` and `selfHeal`, and a `retry` block:

- **A commit is live within one polling interval.** ArgoCD runs on a private
  address, so no GitHub webhook can reach it; the intervals are in
  [Platform &rarr; ArgoCD](../platform/argocd.md#configuration).
- **Drift is reverted.** A resource edited or deleted by hand is put back on
  the next reconcile, in the platform as much as in the workloads.
- **A failed sync retries itself.** ArgoCD never re-attempts a failed sync of
  the same revision unless the Application has a `retry` block, which is why
  every `application.yaml` carries one. Once its attempts run out the
  Application stays OutOfSync until its revision changes or it is synced by
  hand:

    ```bash
    argocd app sync <application>
    ```

- **Patching a generated Application's `spec` achieves nothing.** The next
  ApplicationSet reconcile copies the file back over it. That includes
  switching automated sync off: the only rollback is a revert commit — see
  [Rolling back a bad sync](../operations/troubleshooting.md#rolling-back-a-bad-sync).
- **`argocd` carries no finalizer.** The ApplicationSet deletes a generated
  Application whose file or generator path goes away, and with the resources
  finalizer that would delete ArgoCD itself; without it the objects stay.
- **One exception to `prune`, and one annotation.** `kube-vip` syncs with
  `prune: false`, because its objects are the only thing holding the API VIP;
  copy the `syncPolicy` from any other sibling. Elsewhere a resource whose
  deletion would take more than itself carries a per-resource
  `argocd.argoproj.io/sync-options: Prune=false` instead: a Namespace, an
  AppProject, a CloudNativePG `Cluster` and its backup bucket. A removed policy
  or manifest still prunes; the container it lived in stays.

## Bootstrap convergence

Nothing orders the Applications. On a fresh cluster the ApplicationSet
generates all of them at once and they converge on their own: a sync that
fails because a kind does not exist yet is retried once the chart that ships
it has landed, and a resource that applies but cannot go Ready waits without
failing anything. What each component waits for is in
[Platform &rarr; Rollout order](../platform/index.md#rollout-order).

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

Moving a manifest between directories is not a move to ArgoCD: the old
Application sees a tracked resource vanish and, with `prune: true`, deletes
it; the new one recreates it, possibly seconds later. For a `ClusterSecretStore`
that is an outage of every secret; for a child `Application` with the resources
finalizer, of everything it deployed. A move takes two merges:

1. Annotate the resource where it is, and let that sync:

    ```yaml
    annotations:
      argocd.argoproj.io/sync-options: Prune=false
      argocd.argoproj.io/compare-options: IgnoreExtraneous
    ```

    Both are read off the **live** object. `Prune=false` stops whichever
    Application prunes first; `IgnoreExtraneous` keeps the old Application
    Synced while it still sees the resource.
2. Move the file, keeping the annotations. The new Application takes over the
   tracking annotation. If the old one stays OutOfSync with a
   `SharedResourceWarning`, it is rendering the file from its manifest cache;
   hard-refresh it.

The annotations can go once the second change has synced.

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
