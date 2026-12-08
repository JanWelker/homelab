---
name: alert-review
description: Review what Alertmanager sent over a period and cut the noise without losing signal, by fixing the cause or the rule in YAML, never by a silence. Use when the user says "i received a lot of alertmanager emails the last days, analyze the alarms", "check the alertmanagers email alert for today", "can we reduce the alarms or are they all important", "we have some wanted drops we can not turn off, can we ignore those from alerts while keeping all other drops", "make sure we have alerting (incl. email) for X like for Y", "disable the alarms for <component>", or "do i get alerts for <event>". Covers pulling the alert history, grouping it, sorting each alert into real problem / wanted event / bad rule, and where each fix goes. For a single firing alert use argo-triage; for turning Hubble verdicts into policy rules use network-policy-audit.
---

# alert-review

Routing, grouping and the mail limits are in
`docs/platform/monitoring.md#alerting`; log alerts in
`docs/platform/logging.md#alerting`. Rules live with their component
(`PrometheusRule` next to it, `payload/platform/logging/loki-rules.yaml` for
log alerts). Every fix is a PR; no `amtool silence`, no `kubectl edit`.

## 1. Pull the history

```bash
export KUBECONFIG=$PWD/output/kubeconfig
kubectl -n monitoring port-forward svc/kube-prometheus-stack-prometheus 9090 &
# every alert that fired in the window, with how long
curl -s 'localhost:9090/api/v1/query' --data-urlencode \
  'query=count_over_time(ALERTS{alertstate="firing"}[7d])' | jq -r '.data.result[] | [.metric.alertname, .metric.namespace, .value[1]] | @tsv' | sort -k3 -nr
```

`ALERTS` holds the metric rules only: the Loki ruler does not remote-write,
and its alerts were most of the mail on 2026-12-08. Count what was sent with
`sum by (integration) (increase(alertmanager_notifications_total[24h]))` and
check `ALERTS` against it. For the log alerts, take each alerting rule from
`svc/loki:3100` `/prometheus/api/v1/rules`, swap `[10m]` for the window and
run it as one instant query; a `query_range` replay at `step=60` runs for
minutes, so background it. Ask for a pasted mail when the window predates
retention.

## 2. Sort each alert

| Kind | Sign | Fix |
| --- | --- | --- |
| Real problem | It points at a broken thing | Fix the thing (`argo-triage`), keep the alert |
| Symptom of another alert | Fires with a cause alert in the same namespace | Inhibit rule in `alertmanager-config.yaml`; the chart's defaults are not inherited |
| Wanted event | Expected and cannot be switched off upstream (an app's phone-home that is a DB setting, a nightly job's in-progress gate) | Exclude exactly that case in the rule's expression (a `dst_name` or `requestURI` filter), or route to `null` when the alert exists as a gate; document why in the component's page |
| Bad rule | Fires on a state that is fine (an old failed Job object, a label that never resolves) | Rewrite the expression; for a chart rule, disable it (`defaultRules.disabled`) and redefine it next to its component |
| Lost-conntrack reply | `HubblePolicyDrops` from a server port to an ephemeral one, no `is_reply`, no `SYN` (RGW to the Gateway's Envoy, identity 8) | Count drops to that identity only with `SYN` (#2002); the extracted `syn` must read `true` on some other drop first |
| Our own code | A detection fires on a step we wrote (`sudo install` in an app repo's workflow on the runners) | Change the code in the owning repo, not the rule |
| Flapping | Fires and resolves inside `group_interval` | Add or lengthen `for:`; check the threshold against a week of the metric |
| Sensor misattribution | A detection event names the wrong process or pod (Tetragon's `ip_output` hands timer-sent TCP ACKs to whatever runs on the CPU) | Keep the detection recording as it is; filter in the alert on a field the event carries. A metric has no packet fields, so move the alert to a Loki rule (`TetragonDnsOutsideCluster`, #1954). The user rejected narrowing the TracingPolicy because it weakens detection |

Telemetry and version checks are switched off in config, never allowed by a
`toFQDNs` rule; a drop of one is wanted only until the switch lands. The same
goes for cloud credential lookups: a drop to `169.254.169.254` is a client
falling back to a cloud's default credentials, fixed in the client's
config (Trivy on `gcr.io` images, #2004).

Before calling a drop wanted or missing, find who turned it on. A feed or
source enabled in an app's UI (Dependency-Track's runtime config carries an
`UPDATED_AT`) at the moment the drops start is a missing rule; nothing
enabled is a setting to switch off. A short-lived scan or Job pod named in a
drop maps to its image through Tetragon's `process_exec` arguments for that
pod name in Loki.

## 3. Prove the change

Run the new expression against the same window before committing (Prometheus
`query_range`, or Loki through a port-forward): it must stay silent for the
noise and still match one real case. For a missing alert ("alert me on host
firewall drops too"), show it would have fired on a past event.

A filter that returns nothing proves nothing until its inverse returns the
noise: a failed `| json` extraction drops every line silently. After the
merge the Loki ruler lists a new rule within a minute or two, at
`health=unknown` until its first evaluation
(`/prometheus/api/v1/rules` on `svc/loki:3100`).

## 4. Report

A table: alert, count in the window, kind, fix (PR or "keep"). Then the
alerts left untouched and why, so the user can overrule.
