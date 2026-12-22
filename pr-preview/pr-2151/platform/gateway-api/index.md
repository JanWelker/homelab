# Gateway API

[Gateway API](<https://gateway-api.sigs.k8s.io/>) separates the cluster's `Gateway` (addresses, certificates and ports) from each app's `HTTPRoute`. Cilium implements it for [load balancing and TLS termination](<https://homelab.wlkr.ch/architecture/decisions/index.md#gateway-api-not-ingress>).

## At a glance

|  |  |
| --- | --- |
| Namespace | `kube-system`, where Cilium runs |
| Depends on | [Cilium](<https://homelab.wlkr.ch/platform/cilium/index.md>) to implement it, [cert-manager](<https://homelab.wlkr.ch/platform/cert-manager/index.md>) for the wildcard certificates |
| If it is down | Nothing reaches any hostname. Running pods keep running |
| Health check | `kubectl -n kube-system get gateway` → both `PROGRAMMED=True` with an address |
| Files | [`payload/platform/gateway-api/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/gateway-api>), [`payload/platform/gateway-api-crds/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/gateway-api-crds>) |

## Configuration

`gateways.yaml` defines `apps-gateway` for public workloads and `infra-gateway` for LAN-only platform UIs. Routes select listeners by `sectionName`:

| Gateway | Listener | Hostnames | Certificate |
| --- | --- | --- | --- |
| `apps-gateway` | `https` | `*.k8s.wlkr.ch` | `apps-gateway-tls` |
| `apps-gateway` | `https-wollbi` | `*.wollbi.ch`, the neighbourhood sites | `wollbi-gateway-tls` |
| `apps-gateway` | `https-apex` | `wlkr.ch`, the landing page; a hand-made record | `wlkr-apex-tls` |
| `apps-gateway` | `ssh` | `*.ssh.wlkr.ch`, passthrough; see [SSH listener](<#ssh-listener>) | None here |
| `infra-gateway` | `https` | `*.infra.k8s.wlkr.ch` | `infra-gateway-tls` |

For a new domain, add:

1. A `Certificate` in `payload/platform/certificates/certificates.yaml`.
2. An HTTPS listener in `gateways.yaml` referencing it.
3. The zone in external-dns's `domainFilters`; see [external-dns](<https://homelab.wlkr.ch/platform/external-dns/index.md#configuration>).

HTTPS listeners use cert-manager certificates for their hostname patterns. Port 80 and `infra-gateway` admit named namespaces only; `http-redirect.yaml` owns the redirect. The `apps-gateway` annotation tells [external-dns](<https://homelab.wlkr.ch/platform/external-dns/index.md#configuration>) to publish the router's public address, which forwards ports 80 and 443 to the Gateway.

`payload/platform/cilium/rbac-gateway-fix.yaml` supplies Ingress and IngressClass read access missing with the Ingress controller disabled. Retry removing it on a chart major.

### Backend protocol

`gatewayAPI.enableAppProtocol` lets Envoy use h2c instead of HTTP/1.1 for Service ports declaring `appProtocol: kubernetes.io/h2c`. The Gateway translates gRPC-web to native gRPC for the [Argo CD CLI](<https://homelab.wlkr.ch/platform/argocd/index.md#cli-access>) `GRPCRoute`.

`make install-cilium` applies `standard-install.yaml` before Argo CD starts. It reads the tag from `gateway-api-crds`, which applies `config/crd/standard`.

### SSH listener

Each agent chart ships a `TLSRoute` for `<session>.ssh.wlkr.ch`, carrying SSH over TLS on port 443.

| Setting | Why |
| --- | --- |
| `mode: Passthrough` | Cilium rejects `TLSRoute` with `Terminate`; passthrough forwards by SNI |
| Certificate in the session namespace | The pod terminates TLS using its `letsencrypt-prod` certificate |
| `allowedRoutes.kinds: TLSRoute` | Rejects accidental `HTTPRoute` attachments |
| `TLSRoute` `v1` | Standard CRD; replaces unserved `v1alpha2`. Restart `cilium-operator` after CRD changes ([why](<https://homelab.wlkr.ch/platform/cilium/index.md#pitfalls>)) |

DNS needs no record by hand: [external-dns](<https://homelab.wlkr.ch/platform/external-dns/index.md#configuration>) reads the `TLSRoute` hostnames and publishes the router's public address, as for an `HTTPRoute`. A client connects with a TLS tunnel as its `ProxyCommand`, for example `openssl s_client -quiet -connect %h:443 -servername %h`.

Envoy checks its egress against the backend like any Gateway traffic, so the agents' namespace must admit the `ingress` entity on the SSH port; see [Security Policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#network-policies>).

## Usage

Where the chart renders an `HTTPRoute` (Argo CD, OpenBao, Grafana), enable it in the values; a route only becomes a file of its own when it targets something the chart does not own, such as the Authentik outpost. Otherwise create an `HTTPRoute` in the app's namespace referencing the right Gateway; [external-dns](<https://homelab.wlkr.ch/platform/external-dns/index.md>) creates the record and the wildcard covers the name:

```yaml
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: my-app
  namespace: my-app
spec:
  parentRefs:
    - group: gateway.networking.k8s.io
      kind: Gateway
      name: apps-gateway
      namespace: kube-system
      sectionName: https
  hostnames:
    - "my-app.k8s.wlkr.ch"
  rules:
    - backendRefs:
        - name: my-app-svc
          port: 80
```

A platform route uses `infra-gateway` and always carries the security headers as a `ResponseHeaderModifier` filter; copy it from `payload/platform/cilium/httproute.yaml`.

### Route hostnames

`apps-gateway` admits every namespace; the `route-hostnames-reserved` [policy](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) reserves names:

| Name | Only from |
| --- | --- |
| Infrastructure names | Explicit owners on `infra-gateway` only; no wildcard routes |
| `<session>.ssh.wlkr.ch`, listed workers | `claude-<session>` |
| `auth.k8s.wlkr.ch`, `vault.infra.k8s.wlkr.ch`, `advent.wollbi.ch`, `fest.wollbi.ch`, `wlkr.ch` | `authentik`, `openbao`, `advent-wollbi`, `fest-wollbi`, `wlkr-ch`; a new name extends `owners` |
| No hostname | `kube-system` |

## Health check

Expect `http=1` (redirect only) on both.

```bash
for gw in apps-gateway infra-gateway; do
  kubectl get gateway "$gw" -n kube-system \
    -o jsonpath='{.metadata.name}: {range .status.listeners[*]}{.name}={.attachedRoutes} {end}{"\n"}'
done
```

### Envoy rollout checks

[Cilium sends Gateway traffic to local Envoy](<https://docs.cilium.io/en/v1.20/network/servicemesh/gateway-api/gateway-api/#externaltrafficpolicy-for-loadbalancer-or-nodeport-services>). With `externalTrafficPolicy: Cluster`, [BGP can keep advertising](<https://docs.cilium.io/en/v1.20/network/bgp-control-plane/bgp-control-plane-configuration/#externaltrafficpolicy-internaltrafficpolicy>); `Local` is [incompatible with L2 announcements](<https://docs.cilium.io/en/v1.20/network/l2-announcements/#limitations>), and its Gateway health-check port does not measure Envoy readiness.

1. In an isolated lab matching the pinned chart and speaker topology, check Service VIPs, policies, DaemonSet strategies, L2 leases and router next hops. Agree the observation window, maximum loss and recovery time per Gateway and path.
2. With synchronized clocks, sample both VIPs from on-link and BGP-routed clients, from baseline through recovery. Use stable, unauthenticated `200` routes. The sampler preserves hostname and TLS verification while bypassing DNS and proxies.

   ```bash
   python3 scripts/probe-gateway.py "$HOST" "$VIP" /healthz --seconds 120 > "$GATEWAY-$PATH_LABEL.csv"
   ```
3. Restart one lab Envoy at a time: each current L2 holder, then a BGP advertising node. Confirm ingress with neighbor MACs and router flow/next-hop evidence (CSV timestamps and source ports when available). If ECMP misses the target, rerun with lab routing selecting it. Log restart, lease/route changes and replacement readiness; restore baseline before continuing.
4. Record failed/total probes (non-200 or curl error), longest failure window and time from restart to sustained success in [\#2125](<https://github.com/JanWelker/homelab/issues/2125>). Note whether traffic moved or the same proxy recovered. If traffic still reaches unavailable Envoy, gate rollout on readiness or tested route withdrawal, then repeat. Measure speaker loss separately from proxy restart.

Public listener hybrid TLS remains gated on stable Cilium 1.21 and Renovate ([\#1919](<https://github.com/JanWelker/homelab/issues/1919>)).

## Pitfalls

> [!CAUTION]
>
> **Always set `sectionName`**
>
> Port 80 admits only `kube-system`, so a route that names no listener fails to attach there; on `apps-gateway` it still attaches to every HTTPS listener it matches.

> [!WARNING]
>
> **Two apps can claim the same hostname**
>
> `apps-gateway` admits routes from every namespace, so a stray `HTTPRoute` can claim any name the policy above does not reserve — see [Security Posture](<https://homelab.wlkr.ch/architecture/security/index.md>).
