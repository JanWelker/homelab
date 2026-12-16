# Trivy Operator

Aqua Security's [Trivy Operator](<https://aquasecurity.github.io/trivy-operator/latest/>) scans everything the cluster runs and writes every result back as a Kubernetes object. Reading those objects is [Vulnerability Triage](<https://homelab.wlkr.ch/operations/vulnerabilities/index.md>); this page is the operator itself, chosen over Kubescape for the reasons in [Design Decisions](<https://homelab.wlkr.ch/architecture/decisions/index.md#trivy-operator-not-kubescape>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `trivy-system` |
| Depends on | [Monitoring](<https://homelab.wlkr.ch/platform/monitoring/index.md>) for the `ServiceMonitor` and the dashboard, [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) for the vulnerability database volume |
| If it is down | Reports expire after `scannerReportTTL` and are not rebuilt; `TargetDown` fires, not `TrivyContainerNotScanned` |
| Health check | `kubectl -n trivy-system get pods,jobs`, then the reconciliation below |
| Dashboard | [Trivy Operator](<https://monitoring.infra.k8s.wlkr.ch/d/trivy-operator-overview>) |
| Files | [`payload/platform/trivy-operator/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/trivy-operator>): the chart, `prometheusrule.yaml`, the `findings-history` and `report-prune` CronJobs, the `sbom-readers.yaml` grant and a dashboard written for this cluster. The namespace labels and the default-deny policy are in [Security Policies](<https://homelab.wlkr.ch/platform/security-policies/index.md>) |

| Scanner | Produces | Answers |
| --- | --- | --- |
| Vulnerability | `VulnerabilityReport` | Which CVEs are in the images we run |
| Exposed secret | `ExposedSecretReport` | Which images have credentials baked in |
| Config audit | `ConfigAuditReport` | Which workloads are misconfigured |
| RBAC assessment | `RbacAssessmentReport` | Which roles grant too much |
| Infra assessment | `InfraAssessmentReport` | Whether the nodes pass CIS |
| Compliance | `ClusterComplianceReport` | CIS 1.23, NSA/CISA 1.0, PSS baseline and restricted |

The `eks-` and `rke2-` compliance specs are for other distributions and are left out rather than reported as failing.

## Configuration

The values in `application.yaml` that are not defaults:

| Setting | Why |
| --- | --- |
| `scannerReportTTL`, `vulnerabilityScannerScanOnlyCurrentRevisions`, `configAuditScannerScanOnlyCurrentRevisions`, `scanJobTTL` | Reports live in etcd. A stale report is rebuilt, superseded ReplicaSets are not scanned, and finished jobs do not accumulate |
| `trivy.image.tag` | Ahead of the chart, whose Trivy has a fixed critical; drop once the chart catches up |
| `builtInTrivyServer: true` | `ClientServer` mode: one `trivy-server` holds the vulnerability database on the PVC. Standalone mode downloads it in every scan job, which meets registry rate limits, and a rate-limited scan reports zero findings rather than an error |
| `ignoreUnfixed: false`, every severity | A finding with no fix is usually the signal that the base image is wrong, and a finding the scanner could not grade is worth reading |
| `ignorePolicy.authentik` | The image carries thousands of unfixed Debian findings and its reports exceed the etcd request limit. The Rego (v0 syntax, `object.get` because `FixedVersion` is absent when there is no fix) drops only findings that have no fix *and* are below HIGH |
| `skipFiles` | Debian's placeholder key in every CloudNativePG image, which serves TLS from certificates of its own, would otherwise sit in every Postgres report. Trivy's Rego input for a secret has no path, so an ignore policy could only drop the `private-key` rule and every real key with it; this skips one exact path |
| `additionalVulnerabilityReportFields` without `Description` and `Links` | A report is one API write, capped at 2 MiB, and `Links` is most of it. An oversized report is rejected with nothing but an operator log line |
| `operator.scanJobTimeout` and `trivy.timeout`, kept equal | The first is the Job's `activeDeadlineSeconds` and kills the pod whatever Trivy is doing; the second is Trivy's own flag and only fires if it is the shorter. Raising one alone does nothing |
| `accessGlobalSecretsAndServiceAccount: false` | The default grants read on every Secret so scan jobs can borrow `imagePullSecrets`; every image here is public. A private image would raise `TrivyContainerNotScanned`. The flag also drops `nodes/proxy`, which node-collector needs for the kubelet CIS checks, so `node-collector-rbac.yaml` grants it back. The Job runs as the operator's ServiceAccount, the chart has no other, so it cannot be narrower |
| `clusterSbomCacheEnabled: false` | With the cache, every workload after the first to use an image gets an `SbomReport` from the cached SBOM and no `VulnerabilityReport`. Upstream: [trivy-operator\#1668](<https://github.com/aquasecurity/trivy-operator/issues/1668>) |
| `configFile` with `scan.skip-version-check` and `scan.disable-telemetry` | The operator mounts it into every scan job as `trivy.yaml`. Trivy's version check and its usage telemetry share one request to `check.trivy.dev`, so switching off one still sends it; the server never makes the call, only the scan jobs |
| `scanJobCustomVolumes` with `trivy-gcr-credential-helper` | Trivy's `gcr.io` login falls back to Google's default credentials, which probe the metadata server; `TokenSources: ["store"]` keeps the pull anonymous |
| `metricsVulnIdEnabled: false` | One series per CVE per container is a six-figure cardinality, and every label is already in the report |
| `compliance.reportType: summary` | The collector skips reports in `all` format, so `trivy_compliance_info` disappears and the dashboard's failing-controls table empties. The `status` label is title-cased: `Fail`, `Pass` |
| Control-plane tolerations on `nodeCollector` and `scanJobTolerations` | Without them the CIS infra assessment covers only the workers and reports a clean control plane it never looked at |
| `enforce: privileged`, `audit`/`warn: restricted` on the namespace, in `payload/platform/security/pod-security.yaml` | node-collector hostPath-mounts `/var/lib/etcd`, `/var/lib/kubelet`, `/etc/kubernetes` and `/etc/cni/net.d`, which `baseline` forbids. Scan jobs themselves drop all capabilities and run read-only |
| `resources` on the operator | Its cache holds every report, mostly `SbomReport`s. At the limit it is OOM-killed mid-write, so reports silently never appear |
| `logDevMode: false` | Its `V(1)` lines are the only way to see decisions the operator makes silently, but it switches logging to console encoding |

### Alerting

The rules in `prometheusrule.yaml`. Reports expire and are rebuilt every `scannerReportTTL`, so a "new" finding is one absent from the reports an `offset` earlier rather than from the previous scrape, and every rule waits longer than a rebuild.

| Alert | Fires when | Why this shape |
| --- | --- | --- |
| `TrivyContainerNotScanned` | A running container has no `VulnerabilityReport` while the operator is scraped | A rejected report is never written and looks like a clean one; only reconciling against what runs finds it |
| `TrivyExposedSecretNew` | A secret finding, by rule and path, was in no report an `offset` earlier, whichever container carried it | An accepted finding never clears, so an absolute rule would fire forever; and the same finding in a new pod is not new |
| `TrivyRbacCriticalNew` | A Role or ClusterRole gains a critical finding it did not have an `offset` earlier | Every critical ClusterRole is a chart's operator role or Kubernetes' own, see [Vulnerability Triage](<https://homelab.wlkr.ch/operations/vulnerabilities/index.md#what-is-load-bearing>); what matters is a new one |
| `TrivyConfigAuditCritical` | Any workload fails a critical config-audit check | A critical misconfiguration is fixed, not accepted, so the rule is absolute |
| `TrivyComplianceRegression` | A framework has more failing controls than an `offset` earlier | Compliance is recomputed on `compliance.cron`; a `for` spanning two runs makes it drift, not a rebuild |

The two "new" rules also require the operator to have been reporting at that offset, so a fresh cluster does not page on every existing finding.

`TrivyContainerNotScanned` compares every running container against the containers that have a `VulnerabilityReport` and names the difference:

```promql
count by (namespace, container) (
  kube_pod_container_info
  * on (namespace, pod) group_left ()
  (max by (namespace, pod) (kube_pod_status_phase{phase="Running"} == 1))
)
unless on (namespace, container)
count by (namespace, container) (
  label_replace(trivy_image_info, "container", "$1", "container_name", "(.+)")
)
```

- **Keyed on `(namespace, container)`, not the digest**: containerd's platform digest and the registry's tag digest differ permanently for mirrored images.
- **Restricted to `Running` pods**, or every completed Job counts as unscanned.
- **A `for` of several sweeps**, so TTL churn does not page.

The dashboard's stat and by-severity panels take `max by (image_digest)` before summing, and workload panels join ReplicaSets against `kube_replicaset_spec_replicas > 0`, so a finding counts once per image and a superseded revision drops out. The "Worst workloads" table stays per container on purpose: it answers where a finding runs.

### History

Reports live for `scannerReportTTL` and Prometheus for its `retention`, so neither can answer whether a count went up over a quarter. The `findings-history` CronJob in `findings-history.yaml` lists every report kind on its schedule and prints one JSON line per namespace, and per compliance framework, to stdout; Alloy ships it like any container log and Loki keeps that one stream far longer than the rest (`retention_stream` in `loki/application.yaml`). The dashboard's last row reads it. Images are counted once per digest per namespace, the same rule the dashboard applies.

```text
{namespace="trivy-system", container="findings-history"} | json | kind="vulnerabilities" | namespace="argocd"
```

### SBOM export

`sbomGenerationEnabled` makes the operator write one CycloneDX `SbomReport` per container next to the `VulnerabilityReport`. Nothing here reads them; [Dependency-Track](<https://homelab-apps.wlkr.ch/dependency-track/>) in the workloads repository uploads every one of them nightly and keeps the history Trivy's expiring reports cannot. `sbom-readers.yaml` is the `ClusterRole` and binding that let its upload job list them, and the ReplicaSets and Jobs, so it can skip the reports of superseded revisions and finished Jobs: the `apps` project may not create cluster-scoped RBAC, and which workload reads the operator's findings is decided here.

### Report pruning

`SbomReport`s and `ExposedSecretReport`s carry no TTL, unlike the `VulnerabilityReport`s: they live as long as the scanned ReplicaSet, and Deployments keep ten superseded revisions scaled to zero. The reports are most of etcd's bytes, and each API server holds them decoded in its watch cache. The `report-prune` CronJob in `report-prune.yaml` deletes the two kinds on its schedule for every ReplicaSet scaled to zero; the Dependency-Track upload skips those anyway, and the two `ScanOnlyCurrentRevisions` settings keep the operator from writing them again. It also deletes ownerless reports, which garbage collection never reaches, the leftovers of the disabled cluster SBOM cache, and every report of a Job: `targetWorkloads` leaves `job` out, because the operator rescans a finished Job daily and the workload sharing its image is scanned. CronJobs stay.

## Usage

The dashboard is a summary; the objects have the detail.

```bash
# What has been scanned, worst first
kubectl get vulnerabilityreports -A --sort-by='.report.summary.criticalCount'

# The findings themselves, for one workload
kubectl get vulnerabilityreports -n <ns> <name> -o json \
  | jq '.report.vulnerabilities[]
        | select(.severity=="CRITICAL")
        | {id: .vulnerabilityID, pkg: .resource,
           installed: .installedVersion, fixed: .fixedVersion}'

# Misconfiguration, RBAC and node checks
kubectl get configauditreports -A
kubectl get rbacassessmentreports,clusterrbacassessmentreports -A
kubectl get infraassessmentreports -A

# Which compliance controls are failing
kubectl get clustercompliancereports k8s-cis-1.23 -o json \
  | jq '.status.summary, (.status.summaryReport.controlCheck[]
        | select(.totalFail > 0))'
```

## Health check

Reconcile running containers against scanned ones, keyed on `(namespace, container)` like the alert; the output is every running container with no `VulnerabilityReport`, and healthy is an empty output:

```bash
comm -23 \
  <(kubectl get pods -A --field-selector status.phase=Running -o json \
      | jq -r '.items[] | .metadata.namespace as $ns | .spec.containers[] | "\($ns) \(.name)"' | sort -u) \
  <(kubectl get vulnerabilityreports -A -o json \
      | jq -r '.items[] | "\(.metadata.namespace) \(.metadata.labels["trivy-operator.container.name"])"' | sort -u)
```

> [!CAUTION]
>
> **Zero is not the same as clean**
>
> A zero may be a clean image or a failed scan (rate limit, timeout, unresolvable image). Check the object carries a real digest before believing it, and `kubectl -n trivy-system get jobs` when one never appears; the `vulnerability-triage` skill starts here.

## Pitfalls

Four ways a workload ends up with no `VulnerabilityReport`, all silent from the outside:

| Symptom | Cause | Where to look |
| --- | --- | --- |
| No report, no `SbomReport`, operator logs `ResourceExhausted ... larger than max` or `etcdserver: request is too large` | The report exceeds the API write ceiling | Operator log. Fix: the fields and ignore policies above |
| No report, Job events show `DeadlineExceeded` | `scanJobTimeout` elapsed on a large image | `kubectl -n trivy-system get events --field-selector reason=DeadlineExceeded`, before `scanJobTTL` deletes the Job |
| Some containers of a multi-container workload missing; job succeeded; log has `failed to analyze layer ... unexpected EOF` | A scan container died reading the image and the operator keeps only containers that exited 0. Hits workloads with several containers on one image (Rook, Cilium) | Scan job pod logs |
| Reports missing at random, operator restart count climbing, last state `OOMKilled` | The report cache outgrew the memory limit | `kubectl -n trivy-system get pod -l app.kubernetes.io/name=trivy-operator -o jsonpath='{..lastState}'`. Fix: `resources` in `application.yaml` |
| `SbomReport` exists, no `VulnerabilityReport` | SBOM cache reuse path ran `trivy sbom` and produced nothing | Confirm `clusterSbomCacheEnabled` is off |

A completed scan job counts against `concurrentScanJobsLimit` until `scanJobTTL` deletes it, so a backlog drains in batches of the limit, the chart's default, once per TTL; that is the expected shape, not a stall.
