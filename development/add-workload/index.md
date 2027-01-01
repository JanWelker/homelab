# Adding a Workload

Workloads live in [`JanWelker/homelab-apps`](<https://github.com/JanWelker/homelab-apps>), not here. The `apps` ApplicationSet generates one ArgoCD Application per `*/application.yaml` in that repository, so adding an application is creating a directory there and pushing it. Why the split exists is in [GitOps Strategy](<https://homelab.wlkr.ch/architecture/gitops/index.md#workloads-live-in-a-second-repository>).

## Rules and platform-side changes

Every directory follows the workloads repository's [conventions](<https://homelab-apps.wlkr.ch/conventions/>), which also list what the platform does without being asked. Two needs reach into this repository first:

| A workload with | Needs here first |
| --- | --- |
| A chart from a new repository | The host in the `apps` project's `sourceRepos` (`payload/platform/argocd-projects/projects.yaml`) and in the repo-server's egress policy (`payload/platform/security/network-policies/argocd.yaml`), or the Application reads `ComparisonError` |
| Secrets from OpenBao | Its namespace on the `openbao-apps` list in `payload/platform/openbao/cluster-secret-store.yaml`, then `make bao-policies` — see [Adding a secret](<https://homelab.wlkr.ch/platform/external-secrets/index.md#adding-a-secret>) |

## Step 1: Create the directory

```bash
git clone git@github.com:JanWelker/homelab-apps.git
cd homelab-apps
mkdir my-app
```

## Step 2: Write the Application

Copy `my-app/application.yaml` from a sibling: [`kneadtime`](<https://github.com/JanWelker/homelab-apps/blob/main/kneadtime/application.yaml>) for plain manifests, or [`dependency-track`](<https://github.com/JanWelker/homelab-apps/blob/main/dependency-track/application.yaml>) for a chart that also needs manifests of its own (a `sources` list, the chart in one entry and the directory in another). The [shared `syncPolicy`](<https://homelab-apps.wlkr.ch/conventions/#8-the-shared-syncpolicy>) keeps the `automated` and `retry` core every Application carries; without `retry` a workload that referenced a platform resource a minute too early stays failed — see [Sync policy](<https://homelab.wlkr.ch/architecture/gitops/index.md#sync-policy>).

## Step 3: Add the manifests

```text
my-app/
├── application.yaml
├── namespace.yaml      # Pod Security labels, sync wave -2
├── database.yaml       # CloudNativePG Cluster and its PodMonitor, sync wave -1, if it needs one
├── backup.yaml         # its backup stanza, sync wave -2, with the database
├── deployment.yaml
├── service.yaml
├── httproute.yaml      # if you want it reachable
└── networkpolicy.yaml  # CiliumNetworkPolicy, sync wave -2
```

`kneadtime` has every file above and is the template; the `homelab-apps` tests hold each one to its rule.

| File | Copy from | Rule |
| --- | --- | --- |
| `namespace.yaml` | [`kneadtime`](<https://github.com/JanWelker/homelab-apps/blob/main/kneadtime/namespace.yaml>) | [4\. Own your namespace](<https://homelab-apps.wlkr.ch/conventions/#4-own-your-namespace>) |
| `database.yaml`, `backup.yaml` | [`kneadtime`](<https://github.com/JanWelker/homelab-apps/blob/main/kneadtime/database.yaml>), [`backup.yaml`](<https://github.com/JanWelker/homelab-apps/blob/main/kneadtime/backup.yaml>); the stanza is in [Backing up a database](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#backing-up-a-database>) | [3\. PostgreSQL](<https://homelab-apps.wlkr.ch/conventions/#3-postgresql-is-always-a-cloudnativepg-cluster>) |
| `networkpolicy.yaml` | [`kneadtime`](<https://github.com/JanWelker/homelab-apps/blob/main/kneadtime/networkpolicy.yaml>) | [5\. Ship a `CiliumNetworkPolicy`](<https://homelab-apps.wlkr.ch/conventions/#5-ship-a-ciliumnetworkpolicy>) |
| `httproute.yaml` | [`kneadtime`](<https://github.com/JanWelker/homelab-apps/blob/main/kneadtime/httproute.yaml>) | [Writing an `HTTPRoute`](<https://homelab-apps.wlkr.ch/conventions/#writing-an-httproute>) |

Wave `-2` on the policy is load-bearing, and a `Cluster` needs the `cnpg-system` rule to go Healthy — see [Sync stuck on the database](<https://homelab-apps.wlkr.ch/conventions/#sync-stuck-on-the-database>). A Prometheus rule belongs in the policy only with a ServiceMonitor, on that port, with `rules.http`; the shape and the rollout are in [Security Policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#network-policies>). DNS and TLS for a route need nothing further — see [Gateway API](<https://homelab.wlkr.ch/platform/gateway-api/index.md>).

### Putting a workload behind Authentik

The steps are in [Adding an application](<https://homelab.wlkr.ch/platform/authentik/index.md#adding-an-application>). It is two pull requests, one here, because a workload must not be able to put itself behind or take itself out from behind the cluster's authentication layer.

## Step 4: Open the pull request

```bash
git checkout -b feat/my-app
git add my-app/
git commit -m "feat: add my-app"
git push -u origin feat/my-app
gh pr create --fill
```

Once merged, the ApplicationSet picks it up within `requeueAfterSeconds` (`payload/workloads/applicationset.yaml`), or at once after **Refresh** in the UI.

## Step 5: Document it

The page goes in the workloads repository at `docs/my-app.md`, registered in its `zensical.toml` under both `nav` and `plugins.llmstxt.sections`, and published to [homelab-apps.wlkr.ch](<https://homelab-apps.wlkr.ch/>); the `--strict` build fails on an unregistered page. It follows the shared skeleton: intro, At a glance, Configuration, Usage, Health check, Pitfalls, and Recovery where a real runbook exists.

## Troubleshooting

| Symptom | Cause and check |
| --- | --- |
| The Application was never generated | Only `*/application.yaml` is read, and a `spec.project` other than `apps`, or `sessions` for `claude-*`, fails the set, naming the file. Read the controller log (below) |
| The Application exists but will not sync | It has exhausted its retries, on a fresh cluster usually against a platform resource that arrived later than the retry budget. `argocd app sync <app>` — see [Sync policy](<https://homelab.wlkr.ch/architecture/gitops/index.md#sync-policy>) |
| `Synced`, health `Unknown`, workload running fine | A wave is waiting on a resource that will never go Healthy, with a database usually the `cnpg-system` rule or its wave — see [Sync stuck on the database](<https://homelab-apps.wlkr.ch/conventions/#sync-stuck-on-the-database>) |
| Pods will not start; events mention a security policy | `enforce` in `namespace.yaml` is stricter than the image needs. Loosen `enforce`, keep `audit` and `warn`, so violations stay in the [audit log](<https://homelab.wlkr.ch/architecture/audit-logging/index.md>) — see [Pod Security Admission](<https://homelab.wlkr.ch/platform/security-policies/index.md#pod-security-admission>) |
| Login redirects in a loop, or every link is `http://` | Requests arrive from Cilium's Envoy inside the [pod subnet](<https://homelab.wlkr.ch/architecture/index.md#cluster-layout>) with TLS terminated at the Gateway. Set the application's trusted-proxy and "overwrite protocol" settings |

```bash
# Why an Application was not generated
kubectl -n argocd logs deploy/argocd-applicationset-controller | tail -50
```
