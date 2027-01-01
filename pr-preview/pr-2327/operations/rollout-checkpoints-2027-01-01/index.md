# Rollout Checkpoints 2027-01-01

Rollout records that sat on the platform reference pages until a documentation review moved them here. Each section names the page that keeps the rule and the repeatable method; what follows is the one-off part, open where its issue is open.

## Kured maintenance gate rollout

Moved from the [Kured](<https://homelab.wlkr.ch/platform/kured/index.md#health-check>) health check: the one-off steps used when the maintenance gate was rolled out and exercised.

Pause reboots during the gate rollout. Verify the DaemonSet has rolled and the rules are evaluating. Port-forward a new Kured pod on `9091` and query what Kured actually sees before releasing the manual lock:

```bash
curl -fsS localhost:9091/api/v1/query --data-urlencode 'query=ALERTS' \
  | jq -r '.data.result[] | select(.metric.alertstate=="firing") | .metric.alertname'
```

In a controlled exercise, queue a second node while the first recovers. Verify that `KuredMaintenanceNotReady` (or an upstream query error) holds the second drain until telemetry and component health recover, then watch the next sentinel proceed. The proxy relies on exporters to report current state; a fresh scrape timestamp cannot detect an exporter silently replaying cached health.

## Prometheus placement after worker loss

One-off record from [Monitoring](<https://homelab.wlkr.ch/platform/monitoring/index.md#prometheus-placement>): the placement diagnostic was run when a worker, `baldur`, was absent in [\#2121](<https://github.com/JanWelker/homelab/issues/2121>). The owner was to be asked before restoring the node or removing it from the inventory.

## Envoy rollout checks

The rule and the sampler command are in [Gateway API](<https://homelab.wlkr.ch/platform/gateway-api/index.md#envoy-rollout-checks>); this is the lab procedure and its status.

1. In an isolated lab matching the pinned chart and speaker topology, check Service VIPs, policies, DaemonSet strategies, L2 leases and router next hops. Agree the observation window, maximum loss and recovery time per Gateway and path.
2. With synchronized clocks, sample both VIPs from on-link and BGP-routed clients, from baseline through recovery. Use stable, unauthenticated `200` routes. The sampler preserves hostname and TLS verification while bypassing DNS and proxies.

   ```bash
   python3 scripts/probe-gateway.py "$HOST" "$VIP" /healthz --seconds 120 > "$GATEWAY-$PATH_LABEL.csv"
   ```
3. Restart one lab Envoy at a time: each current L2 holder, then a BGP advertising node. Confirm ingress with neighbor MACs and router flow/next-hop evidence (CSV timestamps and source ports when available). If ECMP misses the target, rerun with lab routing selecting it. Log restart, lease/route changes and replacement readiness; restore baseline before continuing.
4. Record failed/total probes (non-200 or curl error), longest failure window and time from restart to sustained success in [\#2125](<https://github.com/JanWelker/homelab/issues/2125>). Note whether traffic moved or the same proxy recovered. If traffic still reaches unavailable Envoy, gate rollout on readiness or tested route withdrawal, then repeat. Measure speaker loss separately from proxy restart.

Status: public listener hybrid TLS remains gated on stable Cilium 1.21 and Renovate ([\#1919](<https://github.com/JanWelker/homelab/issues/1919>)).

## Hubble query redaction

The repeatable check is in [Cilium](<https://homelab.wlkr.ch/platform/cilium/index.md#hubble-query-redaction>); this is the record step that followed it at the redaction cutover.

- Record counts, cutover, historical read access and expiry for rotated files, [Loki](<https://homelab.wlkr.ch/platform/logging/index.md#storage>) and downstream copies in [\#2069](<https://github.com/JanWelker/homelab/issues/2069>).
- Source redaction does not change older records.

## Cephx checkpoints

The rule and the check command are in [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#cephx-keys-stay-on-aes>); the checkpoints of the CSI key rotation are tracked in [\#2217](<https://github.com/JanWelker/homelab/issues/2217>), and `scripts/cephx-check.jq` is its offline check.

## Database archive cutover

The bucket request and its check are in [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#requesting-a-bucket>); this is the checklist for switching a database's Barman archive to its `db-archive` claim.

1. Check `radosgw-admin bucket list` with the gateway's `--rgw-realm`, `--rgw-zonegroup` and `--rgw-zone`. Require `loki`, `offsite` and no `<namespace>-db`. Reserve `obc-<namespace>-db-archive` (`ObjectBucket`) and `db-archive` (claim, ConfigMap and Secret). Rook replaces both generated objects.
2. On a trusted deployment host, run `scripts/check-db-archive.py <namespace> --context <context> --probe` before switching Barman.
3. Require the expected signer, denied cross-bucket listing, multipart readback and cleanup. Keep [existing writers](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#backup-writers>) through archive expiry.

## Quota measurements

The quota rules are in [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#quotas>); this is what to measure before admission stops being advisory.

Record per-prefix peaks through retention, WAL bursts and restore overlap. Compare `radosgw-admin bucket stats --bucket offsite` and `ceph df detail` with recovery demand. Keep [admission](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) advisory until limits leave recovery headroom and backups, pulls and restores succeed.

## Node assessment rollout

The refresh Job and the routine check are in [Trivy Operator](<https://homelab.wlkr.ch/platform/trivy-operator/index.md#health-check>); this is the evidence required before adding untainted workers to it.

1. Confirm the operator wrote each replacement in the same window in Loki:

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
2. The collector can skip kubelet settings silently if `nodes/proxy/configz` fails. For the first worker, confirm `node-collector` reached the API in [Hubble](<https://homelab.wlkr.ch/platform/cilium/index.md#health-check>), check for a successful `nodes/proxy` request in `apiserver_request_total` and compare kubelet findings with the worker's settings. Only failures appear in the report.
3. Require this evidence before adding untainted workers to the CronJob arguments and both `resourceNames` lists in Git. A missing report is awaited and blocks deletions. On `KubeJobFailed`, check Job events and operator logs; restore collection and verify the replacement before continuing.
