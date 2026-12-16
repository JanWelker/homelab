---
name: alert-review
description: Review Alertmanager mail or alert history, explain noise and gaps, or add and tune Prometheus and Loki rules. Use for repeated notifications and routing questions. For a single active incident use argo-triage.
---

# Alert review

Read `docs/platform/monitoring.md#alerting` and `docs/platform/logging.md#alerting`.
Fix the cause or the rule in Git. Do not silence alerts to make a review pass.

## Reconstruct the window

1. Record start, end and timezone. Compare the request with retention; if
   needed, ask for a redacted notification showing the labels and times.
2. Query Prometheus `ALERTS{alertstate="firing"}` over that range. Group by
   alert name, namespace and stable identity. Preserve instance labels when
   separating incidents. `count_over_time` counts samples, not episodes.
3. Check `increase(alertmanager_notifications_total[24h])` by integration
   for a day, adjusting the range to the request. Compare failures, grouping,
   inhibition, repeats and resolved messages. Attempts do not prove delivery
   or identify which alerts were in an email.
4. Loki's ruler does not remote-write here. Read the deployed rules from
   `/prometheus/api/v1/rules` on the Loki service or from
   `payload/platform/logging/loki-rules.yaml`. Replay the **unchanged**
   expression with `query_range` at the evaluation interval. Preserve the
   original lookback and account for `for:`. Check `__error__` and missing
   labels before trusting a zero. A replay estimates firing, not delivery.

## Decide what changes

| Evidence | Action |
| --- | --- |
| Broken job, resource or dependency | Fix it using `argo-triage`; retain the alert. |
| Symptoms of one root cause | Check matching labels and inheritance before adding an inhibition in `alertmanager-config.yaml`. |
| Expected event | Disable unwanted telemetry at the source. Otherwise exclude only the proven case; keep operational gates active even when routed to `null`. |
| Stale state or flapping | Check object age, thresholds and `for:`. For chart defaults disable only the replaced rule and provide its replacement in Git. |
| Unexpected network drop | Establish the intended dependency with `network-policy-audit`. Distinguish requests from replies before changing policy or alerting. |
| Wrong attribution | Verify the raw event actually carries the proposed filter field. Keep collection intact; use a log rule when the metric lacks detail. |

## Verify

Replay old and new expressions on the same window. Show a positive case that
still alerts and a negative one that no longer does; test the excluded set
separately. If no positive control exists, state the gap. Check that
`ruleNamespaceSelector` includes the platform namespace; workload rules
are not loaded. After sync check the ruler's first evaluation and the
Alertmanager route.

Report counts with their units, confidence, disposition and PR per alert.
Redact email addresses, arguments and sensitive labels.
