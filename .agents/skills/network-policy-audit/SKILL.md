---
name: network-policy-audit
description: Review Hubble DROPPED and AUDIT verdicts, explain Cilium connectivity failures, or propose narrow CiliumNetworkPolicy changes. Use for HTTP rules, shared policy consolidation and verification after enforcement changes.
---

# Network policy review

Read `docs/platform/security-policies.md#network-policies` and `#rollout`.
Platform policies live in `payload/platform/security/network-policies/`;
workloads use `<app>/networkpolicy.yaml` in `homelab-apps`. From the
platform root, run `uv sync` and set `HOMELAB_APPS` if the applications
checkout is not `../homelab-apps`. The helper reads both trees.

## Gather evidence

Use the authorised Loki datasource or an existing local connection to Loki.
The helper's `fetch` defaults to `http://localhost:13100`; pass `--loki`
for a different endpoint. An operator can provide the port-forward to
`svc/loki` in `logging` if permitted. Don't assume the reader can do it.

```bash
(
  set -e
  flows=$(mktemp)
  trap 'rm -f "$flows"' EXIT
  uv run python .agents/skills/network-policy-audit/policy_audit.py fetch --since 7d --verdict DROPPED > "$flows"
  uv run python .agents/skills/network-policy-audit/policy_audit.py propose "$flows"
)
```

`DROPPED` selects policy denials during enforcement, excluding the duplicate
policy verdict. Use `AUDIT` only for an audit period. The helper also accepts
Hubble JSON lines. Check the last occurrence against the last rollout and
correlate with application errors; retries, late replies and transient identity
changes are not proof that a rule is missing.

## Review suggestions

- Group by workload, direction, peer and port. Confirm identity labels and
  the owning pod template, including Jobs. `propose` approximates L4 rules;
  it does not evaluate the whole Cilium policy engine. Check cluster-wide
  coverage, both directions and L7 before accepting or dismissing a match.
- Prove the dependency is intended. Avoid granting access to unknown peers,
  an entire namespace or `world` from a partial export. For external services
  prefer the observed name. A Gateway hostname can need both a `toFQDNs`
  rule and egress to the actual backend. For direct Gateway ingress stay at L4.
- For plaintext HTTP crossing namespaces, use the receiving side's recorded
  methods and paths. Matching includes the query string. A missing match
  returns 403 even in audit mode. Don't guess from an incomplete window;
  browser UIs behind the outpost and machine callers have different needs.
  TLS and gRPC stay at L4. Redact query values in reports.

## Consolidate and verify

```bash
uv run python .agents/skills/network-policy-audit/policy_audit.py consolidate
```

Compare selectors, ports, directions and L7 constraints before merging rules.
Read `cluster-wide.yaml` for DNS, init, database backups and default deny.
Keep namespace-specific exceptions local. A rename can prune the old object;
follow `docs/architecture/gitops.md` for ownership moves.

Propose minimal changes in the owning repository and include a redacted
example and a negative control. New policies enforce on arrival. Only change
cluster-wide audit mode for an agreed rollout; the agents roll automatically.
After sync verify the intended traffic succeeds and unrelated denials remain.
