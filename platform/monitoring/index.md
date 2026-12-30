# Monitoring

[kube-prometheus-stack](<https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack>): Prometheus, Grafana, Alertmanager, node-exporter and kube-state-metrics. Prometheus evaluates rules. Alertmanager emails [one mailbox](<https://homelab.wlkr.ch/architecture/limitations/index.md>); [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) gates reboots on the same alerts. The chart's default routing discards every alert.

## At a glance

|  |  |
| --- | --- |
| Namespace | `monitoring` |
| Depends on | [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) for Prometheus, Alertmanager and Grafana volumes, [Authentik](<https://homelab.wlkr.ch/platform/authentik/index.md>) for Grafana login |
| If it is down | No metrics or alerts; [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) blocks reboots |
| Health check | `kubectl -n monitoring get prometheus,alertmanager`; the `Watchdog` alert should always be firing |
| UI | `monitoring.infra.k8s.wlkr.ch` (Grafana), `prometheus.` and `alertmanager.` |
| Files | [`payload/platform/monitoring/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/monitoring>), [`payload/platform/prometheus-operator-crds/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/prometheus-operator-crds>) |

## Configuration

### CRDs

`prometheus-operator-crds` owns the CRDs; their absence delays dependent [syncs](<https://homelab.wlkr.ch/architecture/gitops/index.md#bootstrap-convergence>). Deleting that Application preserves the CRDs and their objects.

> [!WARNING]
>
> **Two versions that have to agree**
>
> Match operator versions. Merge CRD bumps before or alongside the stack.

### Alerting

ESO renders Alertmanager's email configuration into its `configSecret`. Only the password supports a file; login and recipient also stay outside Git.

| Setting in `alertmanager-config.yaml` | Why |
| --- | --- |
| `smtp_smarthost` on the implicit-TLS port | Alertmanager selects TLS from the port; `smtp_require_tls` stays on so a move to the STARTTLS port cannot fall to plaintext |
| `smtp_from` equals the login | mailbox.org refuses a sender the login does not own |
| Grouping by `namespace`, with `group_interval` and `repeat_interval` in hours and a shorter pair for `critical`; resolved notifications sent | mailbox.org caps what an account may send, and a namespace's alerts usually share a cause |
| `Watchdog` routed to `null` | It fires continuously as proof the pipeline is alive; mailed, it would be filtered |
| `VeleroBackupInProgress` routed to `null` | It fires for every nightly backup as [Kured's gate](<https://homelab.wlkr.ch/platform/kured/index.md#configuration>), not as a problem |
| `KubeJobFailed` replaced by `job-rules.yaml` | Old failures stop alerting; Jobs have a start time and no failure timestamp |
| Inhibit rules repeated from the chart defaults, plus `PrometheusScrapeOutage` over `TargetDown` and `OpenBaoNoActiveNode` | A supplied config replaces the whole document; the two only report a missing metric |
| Every templated value through `toJson` | A password with `:`, `#` or a quote cannot break the file |
| `externalUrl` on both `prometheusSpec` and `alertmanagerSpec` in `application.yaml` | A mail's "Source" and Alertmanager links are built from these; unset, they point at the in-cluster Service |

Rules written here; the thresholds are in each file:

| Alert | Fires when |
| --- | --- |
| `CertificateNotReady`, `CertificateExpiringSoon` | A Certificate is not Ready, or is close to expiry |
| `ArgoCDApplicationUnhealthy`, `ArgoCDApplicationOutOfSync` | An Application stays Degraded, Missing or OutOfSync longer than the [retries](<https://homelab.wlkr.ch/architecture/gitops/index.md#sync-policy>) run |
| `ArgoCDApplicationSetReconciliationError` | The ApplicationSet controller reports a reconcile problem |
| `ArgoCDExpectedApplicationMissing`, `ArgoCDExpectedInventoryStale` | A declared Application is missing, or inventory is stale or unreachable |
| `ExternalSecretNotReady`, `PushSecretNotReady` | One is not Ready; after an OpenBao restart every one fires until it is unsealed |
| `NodeRebootPending`, `NodeOsVersionDrift`, `NodeKubeletVersionDrift`, `ControlPlaneVersionLag` | A staged update waits for its reboot, or nodes or API server disagree on versions — see [OS updates](<https://homelab.wlkr.ch/operations/upgrades/index.md#os-updates>) |
| `PrometheusScrapeOutage` | Targets in several namespaces are down at once: Prometheus is cut off, or nodes are gone |
| `KubeClientCertificateExpiringSoon` | The control-plane client certificates come due — see [Control-plane certificates](<https://homelab.wlkr.ch/operations/upgrades/index.md#control-plane-certificates>) |

[`argocd-expected-inventory`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/monitoring/argocd-inventory.yaml>) exports Application names and namespaces from both repositories. Prometheus checks `argocd_app_info` for omissions. Like [Argo CD's repo-server](<https://github.com/argoproj/argo-cd/pull/25127>), the exporter runs Git maintenance in the foreground to prevent zombies. Failed refreshes preserve the snapshot and timestamp.

Set `kv/monitoring/smtp` with `make bao-secrets` or:

```bash
bao kv put kv/monitoring/smtp username=... password=... to=...
```

For another provider, change `smtp_smarthost` and those values.

### Scrape targets

`*SelectorNilUsesHelmValues: false` discovers monitors across namespaces. Workloads target their own namespace without credential-bearing scrape classes or filesystem access. Only `monitoring` supplies `ScrapeConfig` and `Probe`. Keep `honorLabels` for the two-namespace Secret collector feeding `CiliumGatewayCertificatesMissing`; the general collector cannot list Secrets. CoreDNS and etcd use `plain-http`.

`ruleNamespaceSelector` admits `PrometheusRule`s by `kubernetes.io/metadata.name` only from namespaces outside the `apps` project's reach. [Kured](<https://homelab.wlkr.ch/platform/kured/index.md#configuration>) gates reboots on alert names, so a workload's `CephHealthError` could otherwise stop OS updates cluster-wide. List new platform namespaces there.

| Target | Made scrapable by | Notes |
| --- | --- | --- |
| node-exporter | Its own `node-exporter` namespace, running as `spc_t` | Only that namespace is admitted at `privileged` ([Pod Security Admission](<https://homelab.wlkr.ch/platform/security-policies/index.md#pod-security-admission>)); SELinux refuses `container_t` the host's `/proc` |
| kube-scheduler, kube-controller-manager | A per-node `bind-address` patch in `ansible/templates/butane_node_config.yaml.j2` (kubeadm binds them to `127.0.0.1`) | HTTPS with a self-signed certificate, hence `insecureSkipVerify`; the control-plane monitors read the pod's projected token (`controlPlaneScrapeClass`), so no long-lived token Secret exists |
| etcd | A per-node `listen-metrics-urls` patch in the same template (kubeadm listens on `127.0.0.1` only) | Plain HTTP, serving only `/metrics` and `/health`, so its `plain-http` scrape class sends no token; client and peer APIs stay on mTLS |
| Ceph | `monitoring.enabled` on the `CephCluster` — see [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#monitoring>) |  |
| [OpenCode](<https://homelab-apps.wlkr.ch/claude-agents/#usage-metrics>) | `agent-usage-podmonitor.yaml` in `monitoring` | `plain-http` to the session and running workers |
| kube-proxy | Not scraped (`kubeProxy.enabled: false`) | Cilium replaces it; the default would keep `KubeProxyDown` firing forever |
| CRD status fields: CloudNativePG's ObjectStores and Backups | kube-state-metrics' `customResourceState` config in the chart values, one `rbac.extraRules` entry per kind | A `StateSet` per enum field and a `Gauge` per timestamp; the rule that reads a kind sits with its component, in a namespace on the rule list above |
| Pod labels: OpenBao's `openbao-sealed` | kube-state-metrics' `metricLabelsAllowlist` in the chart values | Exported as `label_<name>` on `kube_pod_labels`; only listed labels, since every one adds a series per pod |

### Grafana

| Setting | Why |
| --- | --- |
| `disable_login_form` and `oauth_auto_login` | The URL bounces straight to Authentik; `role_attribute_path` with `role_attribute_strict` maps the three Grafana groups and refuses everyone else, see [Groups and roles](<https://homelab.wlkr.ch/platform/authentik/index.md#groups-and-roles>) |
| `cookie_secure` and `content_security_policy` | HTTPS-only: the session cookie never travels in clear; the shipped CSP limits what pages load |
| `analytics.*` and `disable_gravatar` | Suppress usage reports, update checks and avatar lookups |
| `plugins.disable_plugins` | Skip the optional Assistant onboarding download at startup so Grafana needs no access to shared cloud storage |
| `grafana-oidc.yaml` | The OIDC client is generated into OpenBao and read by both sides — see [Authentik](<https://homelab.wlkr.ch/platform/authentik/index.md#client-secrets>) |
| `grafana.route.main` | The chart renders Grafana's `HTTPRoute`. Prometheus and Alertmanager stay in `httproute.yaml`: their routes point at Authentik's outpost, which no chart template can express |
| `grafana.admin.existingSecret` | Prevents password churn on render. Use expiring [Viewer tokens](<https://monitoring.infra.k8s.wlkr.ch/org/serviceaccounts>); reserve admin for [break-glass](<https://homelab.wlkr.ch/platform/authentik/index.md#when-authentik-is-down>). |
| `grafana.rbac.create: false` with `grafana-sidecar-rbac.yaml`, and `sidecar.*.resource: configmap` | Dashboards and datasources are ConfigMaps, so a ClusterRole bound by a RoleBinding in each `searchNamespace` namespace grants those alone, not the chart's cluster-wide ConfigMaps-and-Secrets pair; the chart's binding is dropped rather than repointed because a `roleRef` is immutable |
| `Recreate` strategy | The old pod must release the RWO dashboard volume before the new pod can start |
| Prometheus and Grafana memory limits well above their requests | Both grow with series count and dashboard load; the limit, sized by the [2.5x-peak rule](<https://homelab.wlkr.ch/platform/index.md#components>), is a ceiling for a runaway |
| Prometheus's memory request at its measured median working set | A request below real use lets a drain move it onto a small worker that swaps until the kubelet goes `NotReady`. 2.5x its peak exceeds every node, so the limit stays under the largest node's allocatable |
| Prometheus `retention` and `retentionSize` | Whichever is hit first wins; the size cap drops the oldest blocks instead of filling the disk and crashlooping Prometheus |
| Alertmanager `automountServiceAccountToken: false`, on the ServiceAccount and in `alertmanagerSpec` | Nothing binds a role to it — the operator talks to the API — so the token would only be a credential in a pod reachable from the Gateway. The operator sets the pod field itself, so the account's setting alone does nothing |

### Dashboards

Prefer chart dashboards. Vendored copies name their upstream tag in the header; Renovate skips them.

| Component | Dashboards | Source |
| --- | --- | --- |
| [Cilium](<https://homelab.wlkr.ch/platform/cilium/index.md>) | Cilium Metrics, Cilium Operator, four Hubble dashboards | Chart: `dashboards`, `operator.dashboards`, `hubble.metrics.dashboards` |
| [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md>) | OpenBao | Chart: `serverTelemetry.grafanaDashboard` |
| [External Secrets](<https://homelab.wlkr.ch/platform/external-secrets/index.md>) | External Secrets Operator | Chart: `grafanaDashboard` |
| [CloudNativePG](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md>) | CloudNativePG | Chart: `monitoring.grafanaDashboard` |
| [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) | Ceph Cluster, Ceph - OSD (Single), Ceph - Pools | Vendored: `rook-ceph/grafana-dashboards.yaml` |
| [Alloy](<https://homelab.wlkr.ch/platform/logging/index.md>) | Alloy / Controller, Alloy / Loki Components, Alloy / Resources | Vendored: `logging/grafana-dashboards.yaml` |
| [Loki](<https://homelab.wlkr.ch/platform/logging/index.md>) | The Loki mixin | Chart: `monitoring.dashboards`, with `monitoring.rules` for the recording rules they read |
| ArgoCD | ArgoCD | Vendored: `argocd-config/grafana-dashboards.yaml` |
| [Tetragon](<https://homelab.wlkr.ch/platform/tetragon/index.md>) | Tetragon | Written for this cluster: `tetragon/grafana-dashboards.yaml`; upstream ships none |
| [GitHub runners](<https://homelab.wlkr.ch/platform/github-runners/index.md>) | GitHub Actions Runners | Written for this cluster: `arc-controller/grafana-dashboards.yaml` |
| [Trivy Operator](<https://homelab.wlkr.ch/platform/trivy-operator/index.md>) | Trivy Operator | Written for this cluster: `trivy-operator/grafana-dashboards.yaml` |
| OpenCode | [AI subscriptions](<https://monitoring.infra.k8s.wlkr.ch/d/ai-subscriptions>) | Local: `monitoring/grafana-dashboards.yaml`; agent-mooring ships none |

## Usage

### Adding a dashboard

In `grafana-dashboards.yaml` beside the platform component, label ConfigMap `<component>-grafana-dashboards` with `grafana_dashboard: "1"`. The sidecar ignores Secrets. For a new platform namespace, add it to `sidecar.dashboards.searchNamespace` and add a RoleBinding in `grafana-sidecar-rbac.yaml`. Exclude `apps` destinations so workloads cannot replace dashboards. UI-only edits live on the PVC and disappear on rebuild.

### Growing the Prometheus volume

Kubernetes cannot expand a StatefulSet's `volumeClaimTemplate`, so raising the request in `application.yaml` does not resize the existing claim. The operator rebuilds the StatefulSet orphaned so the pod survives, logging `recreating StatefulSet because the update operation wasn't possible`.

1. Merge the size bump and wait for the Application to sync.

   ```bash
   kubectl -n argocd get app kube-prometheus-stack -o jsonpath='{.status.sync.status}'
   ```
2. Patch the claim to the same size. This is the one step nothing automates.

   ```bash
   SIZE=$(awk '/prometheusSpec:/{f=1} f&&/storage: /{print $2; exit}' \
     payload/platform/monitoring/application.yaml)
   kubectl -n monitoring patch pvc \
     prometheus-kube-prometheus-stack-prometheus-db-prometheus-kube-prometheus-stack-prometheus-0 \
     --patch "{\"spec\": {\"resources\": {\"requests\": {\"storage\": \"$SIZE\"}}}}"
   ```
3. The claim parks on `FileSystemResizePending` and the filesystem grows at the next mount, so the pod restarts and replays its WAL: a scrape gap of about a minute. Wait for the claim to report the new capacity.

   ```bash
   kubectl -n monitoring get pvc -w \
     -o custom-columns=NAME:.metadata.name,CAP:.status.capacity.storage
   ```

If the operator has not rebuilt the StatefulSet within a sync interval, delete it with `--cascade=orphan`, which keeps the pod and the claim.

```bash
kubectl -n monitoring delete statefulset \
  -l operator.prometheus.io/name=kube-prometheus-stack-prometheus --cascade=orphan
```

Alertmanager and Grafana take the same two steps, with their own claim names.

### Resetting the Grafana admin password

Grafana reads the password only when it creates its database, so changing `kv/monitoring/grafana-admin` later does not change what it checks. Reset it to the value in OpenBao, not a new one: `grafana-admin.yaml` pushes the password with `updatePolicy: IfNotExists`, so OpenBao keeps the first value and a rebuilt Grafana starts from it.

```bash
PASSWORD=$(kubectl -n openbao exec openbao-0 -- \
  bao kv get -mount=kv -field=password monitoring/grafana-admin)
kubectl -n monitoring exec deploy/kube-prometheus-stack-grafana -c grafana -- \
  grafana cli admin reset-admin-password "$PASSWORD"
```

## Health check

```bash
kubectl -n monitoring get prometheus,alertmanager
kubectl -n monitoring get prometheus kube-prometheus-stack-prometheus \
  -o jsonpath='{.spec.serviceMonitorSelector}'   # should print {}
kubectl -n monitoring port-forward svc/kube-prometheus-stack-alertmanager 9093:9093
# then open http://localhost:9093 and check Status -> Config
```

`Watchdog` proves the pipeline only as far as Alertmanager; SMTP auth and an expired password are unmonitored. With the port-forward above, send a test alert; it takes the default `email` route and arrives after `group_wait`:

```bash
curl -s -XPOST http://localhost:9093/api/v2/alerts -H 'Content-Type: application/json' \
  -d '[{"labels":{"alertname":"TestAlert","namespace":"monitoring","severity":"warning"}}]'
```

## Pitfalls

### Prometheus placement after worker loss

Alertmanager's PDB allows one replica down. The single Prometheus needs another eligible worker for its pod and RWO volume.

1. Run the read-only placement diagnostic. `baldur` was absent in [\#2121](<https://github.com/JanWelker/homelab/issues/2121>); confirm with the owner before restoring it or removing it from inventory.

   ```bash
   uv run scripts/prometheus-placement.py --context <read-only> --save-snapshot placement.json
   uv run scripts/prometheus-placement.py --snapshot placement.json  # offline
   ```
2. For each loss, check CPU/memory and flags on surviving workers. Current margins reserve resident requests and count Prometheus once. Immovable-only margins are ceilings; plan displaced placements and verify reclaimable capacity, affinities, priorities and RWO attachment with the scheduler.
3. If any row has no fit, restore/add capacity or move workloads. Reduce requests only with peak-use evidence. In a controlled worker-loss exercise, verify rescheduling, RWO reattachment, fresh scrapes, rule evaluation and blocked-then-resumed [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) checks.
