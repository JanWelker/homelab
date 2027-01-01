---
description: "What to change to run this project against your own hardware, domain, and Git repository."
---

# Adapting This for Your Cluster

This repository documents one homelab, built from the pieces in
[Concepts](concepts.md), with its node names, addresses, domain and Git URL
hardcoded in `payload/` and `ansible/`. Make the changes below in your fork
before step 1 of the [Quickstart](quickstart.md), and push them: ArgoCD reads
Git, not your working tree.

## 1. Fork and repoint ArgoCD

Every ArgoCD `Application` points at this repository; until you change them,
your own commits have no effect. The match ends in `.git`, so the workloads
repository is left alone:

```bash
git grep -lz 'github.com/JanWelker/homelab.git' -- payload/ | \
  xargs -0 perl -pi -e 's|github\.com/JanWelker/homelab\.git|github.com/YOUR_USER/YOUR_REPO.git|g'
```

The workloads repository is a second URL;
`git grep -l 'JanWelker/homelab-apps' -- payload/` lists the three files that
name it. Point them at your fork of [homelab-apps](https://github.com/JanWelker/homelab-apps), and change
the `repoURL` in every `*/application.yaml` of that fork too, or your cluster
deploys the author's applications. Delete the application directories you
will not run, with their prompts in `scripts/bao-secrets.sh`; what the
platform names per workload is in
[GitOps Strategy](architecture/gitops.md#workloads-live-in-a-second-repository).

A private fork also needs
[repository credentials](https://argo-cd.readthedocs.io/en/stable/operator-manual/declarative-setup/#repositories)
in ArgoCD.

## 2. Choose your domain

Five hostname patterns carry traffic, each a listener in
`gateway-api/gateways.yaml`, a zone in external-dns's `domainFilters` and,
for HTTPS, a wildcard `Certificate` in `certificates/certificates.yaml`, all
under `payload/platform/`:

| Pattern | Purpose | In a fork |
| --- | --- | --- |
| `*.k8s.<your-domain>` | user-facing workloads, via `apps-gateway` | rename |
| `*.infra.k8s.<your-domain>` | platform UIs (ArgoCD, Grafana, Hubble, OpenBao, Rook), via `infra-gateway` | rename |
| `*.ssh.<your-domain>` | the [SSH listener](platform/gateway-api.md#ssh-listener) for in-cluster agent sessions | rename, or delete the listener and the zone |
| `wlkr.ch` | the apex landing page on `apps-gateway`: the `https-apex` listener and its exact-name certificate | rename, or delete both and the apex entries in the route-hostname admission policy |
| `*.wollbi.ch` | a second site family on `apps-gateway`, with its own listener and certificate | delete `payload/platform/authentik/secrets-*-wollbi.yaml`, and the `wollbi` entries in the other files `git grep -l wollbi -- payload/` lists |

Replace the first three in one pass. The apex is not in the pattern, and
`git grep -nE "[\"' ]wlkr\.ch[\"' ,]" -- payload/` finds its literals. The pass rewrites hostnames only, so label and
annotation keys such as `homelab.wlkr.ch/backup-exempt` and
`host-firewall.wlkr.ch/exempt` keep the names the workloads and the
[lockout runbook](platform/security-policies.md#host-firewall-lockout) use:

```bash
git grep -lzE '(k8s|ssh)\.wlkr\.ch' -- payload/ | \
  xargs -0 perl -pi -e 's/\b(k8s|ssh)\.wlkr\.ch\b/$1.YOUR-DOMAIN.example/g'
```

You must own the domain: Let's Encrypt's DNS-01 challenge needs write access
to its zone, so `.local`, `.lan` and made-up TLDs fail.

## 3. Point DNS at the gateway IPs

Each Gateway asks for a fixed address in its `spec.addresses`, which must lie
inside the Cilium pools in `payload/platform/cilium/lb-pools.yaml`, or the
Gateway is never programmed:

| Gateway | DNS record |
| --- | --- |
| `apps-gateway` | `*.k8s.<your-domain>` |
| `infra-gateway` | `*.infra.k8s.<your-domain>` |

Change both pools and both `spec.addresses` to free LAN addresses outside the
DHCP range, so the router never hands one out, then create the two wildcard
`A` records. `apps-gateway` also carries an
`external-dns.kubernetes.io/target` annotation, the public address
external-dns publishes for its names: set your own, or delete it to publish
the LAN address — see [external-dns](platform/external-dns.md#configuration)
and [Gateway API](platform/gateway-api.md#configuration). Two more settings decide whether anything answers:

- The `CiliumL2AnnouncementPolicy` in `lb-pools.yaml` answers ARP for them
  from the control planes only, on interfaces matching a pattern: change its
  `nodeSelector` and `interfaces` to fit. L2 needs the addresses in the
  nodes' subnet.
- `payload/platform/cilium/bgp.yaml` also announces them to the router over
  eBGP, and its peer and ASNs must match the inventory (step 5). With no BGP
  router, delete it and `bgp-secret.yaml` beside it, and skip the
  `cilium/bgp` path in `scripts/bao-secrets.sh` as in
  [Quickstart step 11](quickstart.md#setup).

## 4. Set up the DNS-01 solver

`payload/platform/certificates/cluster-issuers.yaml` is written for **AWS
Route53**. Update:

- `email:` — your address, on both issuers. Let's Encrypt sends expiry notices here.
- `region:` — the Route53 region.

DNS hosted elsewhere means more than the matching
[cert-manager DNS-01 provider](https://cert-manager.io/docs/configuration/acme/dns01/):
external-dns is configured for AWS too, and the egress policies of both admit
only that API. `git grep -il route53 -- payload/ scripts/` lists every file,
the credential prompts included.

!!! tip
    Switch `issuerRef` in `certificates.yaml` to `letsencrypt-staging` while iterating: production allows 5 duplicate certificates per week, and a broken solver burns through that in minutes.

## 5. Describe your hardware

Edit `ansible/inventory.yaml`; every variable is in the
[Quickstart table](quickstart.md#setup). Pick `control_plane_vip` on the nodes'
subnet, outside DHCP and distinct from the LoadBalancer pools, and give each
host `ansible_host` and `mac_address` with a matching DHCP reservation — see
[Quickstart &rarr; Other requirements](quickstart.md#other-requirements). The
payload cannot read the inventory, so these files repeat it and must agree:

| File under `payload/platform/` | Setting | Must equal |
| --- | --- | --- |
| `kube-vip/daemonset.yaml` | `address`, `vip_interface` | `control_plane_vip`, `control_plane_vip_interface` |
| `cilium/values.yaml` | `k8sServiceHost`, a literal, since Cilium replaces `kube-proxy`; see [Design Decisions &rarr; Cilium](architecture/decisions.md#cilium-as-cni-replacing-kube-proxy) | `control_plane_vip` |
| `cilium/values.yaml` | `devices`, the interface prefix Cilium binds to | the nodes' NIC name; `ip -br link` on any live Linux booted on the machine usually shows it |
| `cilium/bgp.yaml` | peer and ASNs; see [Cilium](platform/cilium.md#configuration) | `router_ip`, `router_asn`, `cluster_asn` |
| `kubelet-csr-approver/application.yaml` | `providerRegex`, `providerIpPrefixes`: your node names and subnet, or every kubelet certificate is denied; see [metrics-server](platform/metrics-server.md#verifying-the-kubelet-instead-of-trusting-it) | host names, subnet |

A `kube-vip` mismatch fails only at the first sync, when the DaemonSet
replaces the static pods.

Two more places carry the author's network and mail:

- `git grep -nE '10\.[0-9]+\.[0-9]+\.[0-9]+' -- payload/` lists the address
  literals, among them the etcd peers in the
  [host firewall](platform/security-policies.md#host-firewall) and the
  subnets Tetragon's tracing policies treat as internal.
- The mail relay is `smtp_smarthost` in
  `payload/platform/monitoring/alertmanager-config.yaml`, and its name a
  `toFQDNs` entry in `network-policies/monitoring.yaml` — see
  [Alerting](platform/monitoring.md#alerting).

## 6. Backups

The etcd, OpenBao and Velero backups write to three NAS S3 buckets — see
[NAS buckets](operations/backups.md#nas-buckets). Without a NAS, set the
`WRITE_NAS_*` `decide` lines in `scripts/bao-secrets.sh` to `=0` as in
[Quickstart step 11](quickstart.md#setup), and point those writers at other
storage.

## 7. Provisioning access

The SSH key in [Quickstart &rarr; Other requirements](quickstart.md#other-requirements)
is the only way into the nodes: there is no password, no console login and no
rescue path short of reprovisioning.

## 8. The documentation site

To publish your own copy, set `site_url`, `repo_url`, `repo_name`, `copyright`
and [`federated_search`](development/site-search.md#configuration) in
`zensical.toml` and your domain in `docs/CNAME` (or delete it); `docs.yaml`
then publishes to GitHub Pages. Otherwise delete `.github/workflows/docs.yaml`.

## Parts tied to the author's accounts

| Component | Why | Read |
| --- | --- | --- |
| `arc-controller`, `arc-runners` | `githubConfigUrl` names a repository of the author's, and the runners register with a GitHub App installed there | [GitHub runners](platform/github-runners.md#github-app) |
| `argocd-projects` | `sourceRepos` lists the author's chart registries | [ArgoCD &rarr; Projects](platform/argocd.md#projects) |
| Claude agents | `security/claude-agent-rbac.yaml`, the SSH listener and an Argo CD account serve the author's sessions | [Agent RBAC](platform/security-policies.md#agent-rbac) |
| Repository settings | `.github/CODEOWNERS`, `reviewers` and the preset in `renovate.json` name the author's account | [Maintenance](development/maintenance.md) |

To drop a component, delete its directory under `payload/platform/`, the
lines `git grep -n <namespace> -- payload/` lists for each of its namespaces,
and its path in `scripts/bao-secrets.sh` as in
[Quickstart step 11](quickstart.md#setup).
