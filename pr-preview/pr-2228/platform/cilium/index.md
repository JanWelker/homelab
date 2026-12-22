# Cilium

Cilium is the CNI: it replaces `kube-proxy`, terminates ingress through Gateway API, hands out LoadBalancer addresses on a network with no cloud load balancer, encrypts node-to-node traffic, and shows what is talking to what; [why Cilium](<https://homelab.wlkr.ch/architecture/decisions/index.md#cilium-as-cni-replacing-kube-proxy>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `kube-system` |
| Depends on | The Gateway API and Prometheus operator CRDs it renders against, and a `k8sServiceHost` that answers |
| If it is down | Everything. No CNI, no service routing, no ingress, no LoadBalancer addresses |
| Health check | `kubectl -n kube-system exec ds/cilium -- cilium status --brief` |
| UI | `hubble.infra.k8s.wlkr.ch` (Hubble); the same flows in 3D across namespaces at [Flowscape](<https://homelab-apps.wlkr.ch/flowscape/>) |
| Files | [`payload/platform/cilium/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/cilium>) |

## Configuration

| Setting | Why |
| --- | --- |
| `kubeProxyReplacement: true` | Service routing in eBPF. `proxy.disabled` in `ansible/templates/kubeadm.yaml.j2` keeps `kube-proxy` out at init and on every `kubeadm upgrade apply` |
| `k8sServiceHost` as a literal IP | With `kube-proxy` gone Cilium cannot reach the API server through a Service, so it names the [control-plane VIP](<https://homelab.wlkr.ch/operations/control-plane-vip/index.md>) — see [Pitfalls](<#pitfalls>) |
| Gateway API | Replaces an Ingress controller — see [Gateway API](<https://homelab.wlkr.ch/platform/gateway-api/index.md>) |
| `lb-pools.yaml` | One address each for the apps and infra Gateways, announced over L2 ARP so the LAN can find them |
| `bgp.yaml` | Control planes advertise both Gateway `/32`s to the router for VLANs, VPN and port forwards. BGP drops a failed peer after the hold time; LAN clients instead use ARP and the L2 lease. After a UDM Pro reset, run `make config` and restore FRR from `output/router/frr-bgp.conf` with the [password](<#bgp-session-password>) |
| `encryption.type: wireguard` | Pod-to-pod only; `nodeEncryption` is deprecated |
| Hubble, behind the [Authentik](<https://homelab.wlkr.ch/platform/authentik/index.md>) proxy outpost | Hubble has no authentication of its own; the HTTPRoute points at the outpost through a ReferenceGrant in `payload/platform/authentik/` |
| Hubble metrics labelled by namespace | The chart's Hubble dashboards show nothing without them; namespace keeps the series count to the square of the namespace count. The HTTP metric adds workloads, but only for the Gateway's proxied traffic. |
| `hubble.export.static` | Export `DROPPED`, `ERROR`, `AUDIT` and L7 HTTP flows with identities, ports and request line; [Alloy](<https://homelab.wlkr.ch/platform/logging/index.md>) tails the node file into Loki |
| `hubble.redact` | Strip URL queries and passwords, redact headers except `User-Agent` and `Content-Type`, and keep method and path. Policy matching is unchanged; see [verification](<#hubble-query-redaction>) |
| `hostFirewall.enabled: true` | Filters traffic to the node's own addresses, which is every host-networked port, through `CiliumClusterwideNetworkPolicy` objects that select nodes. Nothing is denied on IPv4 until a policy selects the node; IPv6 differs, see [Pitfalls](<#pitfalls>). Rollout and policy in [Host firewall](<https://homelab.wlkr.ch/platform/security-policies/index.md#host-firewall>) |
| `policyAuditMode: false` | Policies are enforced. On, verdicts are logged and not enforced for a rollout's observation week — see [Security Policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#rollout>). Cluster-wide, and blind to L7 rules |
| `rollOutCiliumPods` and `rollOutPods` | ConfigMap checksums restart components when startup settings change. Running pods keep networking during agent restarts; node-local policy updates pause |
| Agent and Envoy `updateStrategy` | Independent limits reduce concurrent disruption without withdrawing routes. A strategy-only change does not restart pods; see [Envoy rollout checks](<https://homelab.wlkr.ch/platform/gateway-api/index.md#envoy-rollout-checks>) |
| `operator.replicas` above one | The operator owns Gateway API reconciliation, LoadBalancer IP allocation and the `cilium-secrets` sync: with one replica, a drain or crash of its node stalls all three until the reschedule. The chart's hostname anti-affinity keeps the replicas apart, so the standby is already running — see the [operator pitfall](<#pitfalls>) |
| The operator's cluster-wide Secret read | The chart grants `get`, `list` and `watch` on all Secrets whenever Gateway API or `bgpControlPlane` is on, with no value to narrow it: the operator copies the certificate Secrets a Gateway names, in any namespace, into `cilium-secrets`. The [log alert](<https://homelab.wlkr.ch/platform/logging/index.md#alerting>) allowlists it |
| `lb-pools.yaml` on `cilium.io/v2` | The storage version for `CiliumLoadBalancerIPPool`; `v2alpha1` is served as deprecated and warns on every sync. `CiliumL2AnnouncementPolicy` has no `v2` yet and stays |
| `cilium-agent` memory limit | It is the one process whose death takes pod networking with it; sized by the [platform rule](<https://homelab.wlkr.ch/platform/index.md>) |
| `trustCRDsExist: true` | The chart otherwise refuses to render while `monitoring.coreos.com/v1` is missing: at bootstrap, before `prometheus-operator-crds` has synced, and in the diff preview |

## Usage

### Installation

Cilium is installed twice, in a sense. `make install-cilium` installs it by Helm, because no pod runs without a CNI and ArgoCD is a pod; ArgoCD then adopts the release. The version comes from `targetRevision` in `application.yaml` — see [Version pins](<https://homelab.wlkr.ch/architecture/gitops/index.md>).

The bootstrap install uses the same `values.yaml`, and has to: the pods roll whenever `cilium-config` changes, so a slimmer bootstrap config would restart every agent the moment ArgoCD adopts the release. The Gateway API CRDs go in first, see the [operator pitfall](<#pitfalls>). The one difference is the three `serviceMonitor.enabled` flags, which `make` turns off because the Prometheus operator CRDs arrive through ArgoCD; ArgoCD adds the monitors back on adoption, rolling the agent and operator once.

### BGP session password

The session is TCP MD5 authenticated with a typed password, since the router needs the same one. Setting or rotating it breaks BGP, and both Gateways with it, until both ends match; L2 still announces them to the flat LAN.

1. `make bao-secrets`, answering for `kv/cilium/bgp`.
2. On the router, in the live FRR and `output/router/frr-bgp.conf`, then `clear bgp *`:

   ```text
   neighbor cilium password <password>
   ```
3. Check the session as in the [Health check](<#health-check>).

## Health check

```bash
kubectl -n kube-system exec ds/cilium -- cilium status --brief
```

It prints `OK`. The BGP session on each control-plane node, `established` with two routes advertised; only control planes peer, so ask that node's agent:

```bash
kubectl -n kube-system exec "$(kubectl -n kube-system get pod -l k8s-app=cilium \
  --field-selector spec.nodeName=<control-plane> -o name)" -- cilium shell -- bgp/peers
```

Hubble answers *what did I just break?* during a network policy rollout — see [Security Policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#usage>). The `hubble` CLI talks to Relay through a port-forward on its default port:

```bash
kubectl -n kube-system port-forward deploy/hubble-relay 4245:4245 &
hubble observe --verdict DROPPED --follow
```

The same verdicts, for the whole Loki retention window, in Grafana:

```text
{job="hubble", verdict="DROPPED"} | json | flow_drop_reason_desc="POLICY_DENIED"
```

### Hubble query redaction

1. After sync and agent rollout, send `GET /hubble-<id>?probe=query-<id>` through an allowed plaintext HTTP L7 policy with a fresh synthetic ID.
2. Find fresh events in Relay (`hubble observe --since 2m --protocol http -o jsonpb`), the [node export and Loki](<https://homelab.wlkr.ch/platform/logging/index.md#sources>). Each must show `GET` and the path in `flow.l7.http`, with neither query nor marker. Missing samples fail.
3. Record counts, cutover, historical read access and expiry for rotated files, [Loki](<https://homelab.wlkr.ch/platform/logging/index.md#storage>) and downstream copies in [\#2069](<https://github.com/JanWelker/homelab/issues/2069>). Source redaction does not change older records.

## Pitfalls

> [!CAUTION]
>
> **`k8sServiceHost` pointed at an address that does not answer takes the cluster down**
>
> Every Cilium pod loses the API server at once, and cluster networking goes with it. The change ordering is in [Control Plane VIP](<https://homelab.wlkr.ch/operations/control-plane-vip/index.md>).

> [!WARNING]
>
> **An operator that starts without the API server leaves the Gateways without certificates**
>
> cilium-operator checks for the Gateway API CRDs once at startup; if that check fails it runs without its Gateway controller until the next restart, and `cilium-secrets` empties. Envoy then resets the TLS handshake on every node without a cached copy, so clients fail depending on the node the router hashes them to. `CiliumGatewayCertificatesMissing` fires; `kubectl -n kube-system rollout restart deploy/cilium-operator` recovers it.

> [!CAUTION]
>
> **A chart default that disappears stays in `cilium-config`**
>
> The bootstrap install's `helm` field manager still co-owns every `cilium-config` key it wrote, so ArgoCD's server-side apply cannot delete one the chart stops rendering: the old value stays live while the rest of the chart assumes the new one. `envoy.xdsMode` is pinned for that reason. Pin such a value in `values.yaml` rather than relying on the default.

> [!WARNING]
>
> **The host firewall drops all node IPv6, with or without a policy**
>
> With `enable-ipv6: false` the datapath has no IPv6 branch, so on the native device and `cilium_host` every IPv6 packet is dropped as `DROP_UNKNOWN_L3` in both directions, before any policy or audit mode ([upstream](<https://github.com/cilium/cilium/issues/47307>)). A client that does not fall back to IPv4 stalls until the node's SLAAC address expires. The drops reach Loki as `DROPPED` flows with a reason other than `POLICY_DENIED`, so `HubblePolicyDrops` and `HostFirewallDrops` stay quiet.
