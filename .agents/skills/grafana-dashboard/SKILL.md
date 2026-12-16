---
name: grafana-dashboard
description: Find, provision or fix Grafana dashboards, missing panels and misleading counts. Use for PromQL or LogQL panels, checking dashboard sources and validating queries against the homelab datasources.
---

# Grafana dashboards

Read `docs/platform/monitoring.md#dashboards` and `#adding-a-dashboard`.
Git owns dashboards. UI-only edits live on the PVC and are lost on rebuild.

## Find the source

1. Check the component's pinned chart for a dashboard switch and render it.
   Prefer that dashboard if it meets the need. Otherwise vendor an official
   dashboard with its source and revision, or document why a local one is
   needed. Keep the monitoring page's source table current.
2. Use a labelled ConfigMap in a watched **platform** namespace. Store one
   dashboard per key as JSON in a block scalar in `grafana-dashboards.yaml`.
   A Secret or workload-namespace ConfigMap will not be read.
3. For a new platform namespace, check `sidecar.dashboards.searchNamespace`,
   its RoleBinding in `grafana-sidecar-rbac.yaml` and exclusion from the
   `apps` project's destinations. Don't extend the watch to workloads.
4. If a dashboard vanished, compare `kubectl get cm -A -l grafana_dashboard=1`
   with the watch list, RBAC, sidecar logs, UID collisions and provisioning
   errors. Distinguish an unprovisioned UI edit from a delivery failure.

## Validate panels

- Use an authorised datasource client or Grafana Explore. Prometheus uses
  `/api/v1/query` or `query_range`; Loki uses `/loki/api/v1/query` or
  `query_range` on `loki.logging.svc.cluster.local:3100` inside the cluster.
  Service proxy and port-forward need separate permissions.
- Expand dashboard variables and check the actual labels, units and time
  range. Test a known populated period and an empty one. Distinguish no
  series, zero and query errors. For counters, rate before summing and
  choose a window spanning several scrapes.
- For per-container reports, restrict to active revisions. Count distinct
  image digests for images and distinct advisory IDs for unique advisories;
  state the unit and grouping in the title. Don't sum the same finding
  across pods. Check report freshness and coverage before interpreting a
  trend. Separate severities when stacking would hide changes.

Report the source, rendered ConfigMap and evidence for each expression.
Include redacted samples or screenshots in the PR. Flag any untested queries;
after sync verify the provisioned UID and panels.
