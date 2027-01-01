# Trivy Operator

[Trivy Operator](<https://aquasecurity.github.io/trivy-operator/latest/>) writes Kubernetes reports for [Vulnerability Triage](<https://homelab.wlkr.ch/operations/vulnerabilities/index.md>). See [why Trivy](<https://homelab.wlkr.ch/architecture/decisions/index.md#trivy-operator-not-kubescape>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `trivy-system` |
| Depends on | [Monitoring](<https://homelab.wlkr.ch/platform/monitoring/index.md>) for the `ServiceMonitor` and the dashboard, [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) for the vulnerability database volume |
| If it is down | Expiring reports disappear; `TargetDown` fires |
| Health check | `kubectl -n trivy-system get pods,jobs`, then the reconciliation below |
| Dashboard | [Trivy Operator](<https://monitoring.infra.k8s.wlkr.ch/d/trivy-operator-overview>) |
| Files | [`payload/platform/trivy-operator/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/trivy-operator>), [Security Policies](<https://homelab.wlkr.ch/platform/security-policies/index.md>) |

| Scanner | Produces | Answers |
| --- | --- | --- |
| Vulnerability | `VulnerabilityReport` | Which CVEs are in the images we run |
| Exposed secret | `ExposedSecretReport` | Which images have credentials baked in |
| Config audit | `ConfigAuditReport` | Which workloads are misconfigured |
| RBAC assessment | `RbacAssessmentReport` | Which roles grant too much |
| Infra assessment | `ClusterInfraAssessmentReport`, `InfraAssessmentReport` | Node and control-plane CIS checks |
| Compliance | `ClusterComplianceReport` | CIS 1.23, NSA/CISA 1.0, PSS baseline and restricted |

The `eks-` and `rke2-` compliance specs are for other distributions and are left out rather than reported as failing.

## Configuration

The values in `application.yaml` that are not defaults:

| Setting | Why |
| --- | --- |
| `scannerReportTTL`, `vulnerabilityScannerScanOnlyCurrentRevisions`, `configAuditScannerScanOnlyCurrentRevisions`, `scanJobTTL` | Expire vulnerability reports, skip superseded ReplicaSets and clean up finished jobs |
| `trivy.image.tag` | Ahead of the chart, whose Trivy has a fixed critical; drop once the chart catches up |
| `builtInTrivyServer: true` | `ClientServer` mode: one `trivy-server` holds the vulnerability database on the PVC. Standalone mode downloads it in every scan job, which meets registry rate limits, and a rate-limited scan reports zero findings rather than an error |
| `ignoreUnfixed: false`, every severity | A finding with no fix is usually the signal that the base image is wrong, and a finding the scanner could not grade is worth reading |
| `ignorePolicy.authentik` | The image carries thousands of unfixed Debian findings and its reports exceed the etcd request limit. The Rego (v0 syntax, `object.get` because `FixedVersion` is absent when there is no fix) drops only findings that have no fix *and* are below HIGH |
| `skipFiles` | Debian's placeholder key in every CloudNativePG image, which serves TLS from certificates of its own, would otherwise sit in every Postgres report. Trivy's Rego input for a secret has no path, so an ignore policy could only drop the `private-key` rule and every real key with it; this skips one exact path |
| `additionalVulnerabilityReportFields` without `Description` and `Links` | A report is one API write, capped at 2 MiB, and `Links` is most of it |
| `operator.scanJobTimeout` and `trivy.timeout`, kept equal | The first is the Job's `activeDeadlineSeconds` and kills the pod whatever Trivy is doing; the second is Trivy's own flag and only fires if it is the shorter. Raising one alone does nothing |
| `accessGlobalSecretsAndServiceAccount: false` | Scans use public images. `node-collector-rbac.yaml` restores `get nodes/proxy` for kubelet CIS checks. The collector shares the operator account; this grant reaches kubelet APIs beyond those checks |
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

Rules and thresholds are in `prometheusrule.yaml`.

| Alert | Fires when | Why this shape |
| --- | --- | --- |
| `TrivyContainerNotScanned` | A running container has no `VulnerabilityReport` while the operator is scraped | A rejected report is never written and looks like a clean one; only reconciling against what runs finds it |
| `TrivyExposedSecretNew` | A secret finding, by rule and path, was in no report an `offset` earlier, whichever container carried it | An accepted finding never clears, so an absolute rule would fire forever; and the same finding in a new pod is not new |
| `TrivyRbacCriticalNew` | A Role or ClusterRole gains a critical finding it did not have an `offset` earlier | Every critical ClusterRole is a chart's operator role or Kubernetes' own, see [Vulnerability Triage](<https://homelab.wlkr.ch/operations/vulnerabilities/index.md#what-is-load-bearing>); what matters is a new one |
| `TrivyConfigAuditCritical` | Any workload fails a critical config-audit check | A critical misconfiguration is fixed, not accepted, so the rule is absolute |
| `TrivyComplianceRegression` | A framework has more failing controls than an `offset` earlier | Compliance is recomputed on `compliance.cron`; a `for` spanning two runs makes it drift, not a rebuild |

The two "new" rules also require the operator to have been reporting at that offset, so a fresh cluster does not page on every existing finding.

`trivy_node_assessment_object_age_seconds` measures creation age per current node. `TrivyNodeAssessmentObjectOld` reports that age; `TrivyNodeAssessmentMissing` flags inventory without an assessment series.

`TrivyContainerNotScanned`:

- **Namespace, container and digest**, including init containers. Prefer immutable pins: containerd can report equivalent indexes. Tags require runtime IDs.
- **Restricted to `Running` pods**, or every completed Job counts as unscanned.
- **A `for` of several sweeps**, so TTL churn does not page.

Dashboard totals count each image digest once. Workload panels exclude scaled-down ReplicaSets; "Worst workloads" shows each affected container.

### History

`findings-history.yaml` logs summaries per namespace and compliance framework, counting each digest once per namespace. Loki's `retention_stream` keeps them beyond Prometheus retention for the dashboard's last row.

```text
{namespace="trivy-system", container="findings-history"} | json | kind="vulnerabilities" | namespace="argocd"
```

### SBOM export

`sbomGenerationEnabled` makes the operator write one CycloneDX `SbomReport` per container next to the `VulnerabilityReport`. Nothing here reads them; [Dependency-Track](<https://homelab-apps.wlkr.ch/dependency-track/>) in the workloads repository uploads them nightly and keeps the history Trivy's expiring reports cannot. `sbom-readers.yaml` is the `ClusterRole` and binding that let its upload job list them, and the ReplicaSets and Jobs, so it can skip superseded revisions and finished Jobs: the `apps` project may not create cluster-scoped RBAC, and which workload reads the operator's findings is decided here.

### Report pruning

`SbomReport`s and `ExposedSecretReport`s carry no TTL, unlike the `VulnerabilityReport`s: they live as long as the scanned ReplicaSet, and Deployments keep ten superseded revisions scaled to zero. The reports are most of etcd's bytes, and each API server holds them decoded in its watch cache. `report-prune.yaml` deletes the two kinds on its schedule for every ReplicaSet scaled to zero; the Dependency-Track upload skips those anyway, and the two `ScanOnlyCurrentRevisions` settings keep the operator from writing them again. It also deletes ownerless reports, which garbage collection never reaches, the leftovers of the disabled cluster SBOM cache, and every report of a Job: `targetWorkloads` leaves `job` out, because the operator rescans a finished Job daily and the workload sharing its image is scanned. CronJobs stay.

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

Use `TrivyContainerNotScanned` for images. Existing node assessments bypass collection and lack automatic expiry. [`node-assessment-refresh.yaml`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/trivy-operator/node-assessment-refresh.yaml>) renews the oldest report past `MAX_AGE` or predating the node's last Ready transition. Each run logs the old findings by ID, deletes that report conditionally and waits for a new UID under the same node.

After maintenance, compare creation times, scanner versions and the Job's `before` and `renewed` summaries:

```bash
kubectl get nodes
kubectl get clusterinfraassessmentreports \
  -o 'custom-columns=NODE:.metadata.labels.trivy-operator\.resource\.name,REPORT:.metadata.name,SCANNER:.report.scanner.version,CREATED:.metadata.creationTimestamp'
kubectl -n trivy-system logs -l app.kubernetes.io/name=node-assessment-refresh --prefix
```

Confirm the operator wrote each replacement in the same window in Loki:

```text
{job="kubernetes-audit", verb=~"create|update"}
  | json
  | stage="ResponseComplete"
  | user_username="system:serviceaccount:trivy-system:trivy-operator"
  | objectRef_apiGroup="aquasecurity.github.io"
  | objectRef_resource="clusterinfraassessmentreports"
  | objectRef_name!=""
  | responseStatus_code >= 200
  | responseStatus_code < 300
  | line_format "{{.objectRef_name}}"
```

The collector can skip kubelet settings silently if `nodes/proxy/configz` fails. For the first worker, confirm `node-collector` reached the API in [Hubble](<https://homelab.wlkr.ch/platform/cilium/index.md#health-check>), check for a successful `nodes/proxy` request in `apiserver_request_total` and compare kubelet findings with the worker's settings. Only failures appear in the report.

Require this evidence before adding untainted workers to the CronJob arguments and both `resourceNames` lists in Git. A missing report is awaited and blocks deletions. On `KubeJobFailed`, check Job events and operator logs; restore collection and verify the replacement before continuing.

## Pitfalls

How reports go missing, mostly silently:

| Symptom | Cause | Where to look |
| --- | --- | --- |
| No report, no `SbomReport`, operator logs `ResourceExhausted ... larger than max` or `etcdserver: request is too large` | The report exceeds the API write ceiling | Operator log. Fix: the fields and ignore policies above |
| No report, Job events show `DeadlineExceeded` | `scanJobTimeout` elapsed on a large image | `kubectl -n trivy-system get events --field-selector reason=DeadlineExceeded`, before `scanJobTTL` deletes the Job |
| Some containers of a multi-container workload missing; job succeeded; log has `failed to analyze layer ... unexpected EOF` | A scan container died reading the image and the operator keeps only those that exited 0. Hits several containers on one image (Rook, Cilium) | Scan job pod logs |
| Reports missing at random, operator restart count climbing, last state `OOMKilled` | The report cache outgrew the memory limit | `kubectl -n trivy-system get pod -l app.kubernetes.io/name=trivy-operator -o jsonpath='{..lastState}'`. Fix: `resources` in `application.yaml` |
| `SbomReport` exists, no `VulnerabilityReport` | The SBOM cache | Confirm `clusterSbomCacheEnabled` is off |
| Node without an assessment, operator logs `no compliance commands found` | The checks bundle, the collector's only working source of commands, did not download | [Hubble](<https://homelab.wlkr.ch/platform/cilium/index.md#health-check>) drops from the operator; the `checks-bundle` policy must name the registry of `policies.bundle.oci.ref` in ConfigMap `trivy-operator` |

A completed scan job counts against `concurrentScanJobsLimit`, the chart's default, until `scanJobTTL` deletes it, so a backlog drains in batches of the limit once per TTL: expected, not a stall.
