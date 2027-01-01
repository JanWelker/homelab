# Adapting This for Your Cluster

This repository documents one homelab, built from [Concepts](<https://homelab.wlkr.ch/concepts/index.md>), with its node names, addresses, domain and Git URL hardcoded in `payload/` and `ansible/`. Make these changes in your fork before [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md>) step 1 and push them: ArgoCD reads Git, not your working tree.

## 1\. Fork and repoint ArgoCD

Every ArgoCD `Application` points at this repository, so your commits do nothing until you change them. The match ends in `.git`, leaving the workloads repository alone:

```bash
git grep -lz 'github.com/JanWelker/homelab.git' -- payload/ | \
  xargs -0 perl -pi -e 's|github\.com/JanWelker/homelab\.git|github.com/YOUR_USER/YOUR_REPO.git|g'
```

The workloads repository is a second URL; `git grep -l 'JanWelker/homelab-apps' -- payload/` lists three files. Point them at your fork of [homelab-apps](<https://github.com/JanWelker/homelab-apps>) and change the `repoURL` in every `*/application.yaml` there, or your cluster deploys the author's applications. Delete application directories you will not run, with their prompts in `scripts/bao-secrets.sh`; see [GitOps Strategy](<https://homelab.wlkr.ch/architecture/gitops/index.md#workloads-live-in-a-second-repository>).

A private fork also needs ArgoCD [repository credentials](<https://argo-cd.readthedocs.io/en/stable/operator-manual/declarative-setup/#repositories>).

## 2\. Choose your domain

Five hostname patterns carry traffic, each a listener in `gateway-api/gateways.yaml`, a zone in external-dns's `domainFilters` and, for HTTPS, a wildcard `Certificate` in `certificates/certificates.yaml`, all under `payload/platform/`:

| Pattern | Purpose | In a fork |
| --- | --- | --- |
| `*.k8s.<your-domain>` | workloads, via `apps-gateway` | rename |
| `*.infra.k8s.<your-domain>` | platform UIs (ArgoCD, Grafana, Hubble, OpenBao, Rook), via `infra-gateway` | rename |
| `*.ssh.<your-domain>` | the [SSH listener](<https://homelab.wlkr.ch/platform/gateway-api/index.md#ssh-listener>) for agent sessions | rename, or delete the listener and zone |
| `wlkr.ch` | the apex landing page: the `https-apex` listener and its certificate | rename, or delete both and the apex entries in the route-hostname admission policy |
| `*.wollbi.ch` | a second site family with its own listener and certificate | delete `payload/platform/authentik/secrets-*-wollbi.yaml` and the `wollbi` entries `git grep -l wollbi -- payload/` lists |

Replace the first three in one pass. The apex is not in the pattern; `git grep -nE "[\"' ]wlkr\.ch[\"' ,]" -- payload/` finds its literals. The pass rewrites hostnames only, so label and annotation keys such as `homelab.wlkr.ch/backup-exempt` and `host-firewall.wlkr.ch/exempt` keep the names the workloads and the [lockout runbook](<https://homelab.wlkr.ch/platform/security-policies/index.md#host-firewall-lockout>) use:

```bash
git grep -lzE '(k8s|ssh)\.wlkr\.ch' -- payload/ | \
  xargs -0 perl -pi -e 's/\b(k8s|ssh)\.wlkr\.ch\b/$1.YOUR-DOMAIN.example/g'
```

You must own the domain: DNS-01 needs write access to its zone, so `.local`, `.lan` and made-up TLDs fail.

## 3\. Point DNS at the gateway IPs

Each Gateway asks for a fixed address in `spec.addresses`, which must lie inside the Cilium pools in `payload/platform/cilium/lb-pools.yaml`, or it is never programmed:

| Gateway | DNS record |
| --- | --- |
| `apps-gateway` | `*.k8s.<your-domain>` |
| `infra-gateway` | `*.infra.k8s.<your-domain>` |

Change both pools and both `spec.addresses` to free LAN addresses outside the DHCP range, then create the two wildcard `A` records. `apps-gateway` also carries an `external-dns.kubernetes.io/target` annotation, the public address external-dns publishes: set your own, or delete it to publish the LAN address — see [external-dns](<https://homelab.wlkr.ch/platform/external-dns/index.md#configuration>) and [Gateway API](<https://homelab.wlkr.ch/platform/gateway-api/index.md#configuration>). Two more settings:

- The `CiliumL2AnnouncementPolicy` in `lb-pools.yaml` answers ARP from the control planes only, on interfaces matching a pattern: change its `nodeSelector` and `interfaces`. L2 needs the addresses in the nodes' subnet.
- `payload/platform/cilium/bgp.yaml` also announces them over eBGP; its peer and ASNs must match the inventory (step 5). With no BGP router, delete it and `bgp-secret.yaml`, and skip the `cilium/bgp` path in `scripts/bao-secrets.sh` as in [Quickstart step 11](<https://homelab.wlkr.ch/quickstart/index.md#setup>).

## 4\. Set up the DNS-01 solver

`payload/platform/certificates/cluster-issuers.yaml` is written for **AWS Route53**. Update:

- `email:` — your address, on both issuers, for Let's Encrypt's expiry notices.
- `region:` — the Route53 region.

Other DNS hosting needs more than the matching [cert-manager DNS-01 provider](<https://cert-manager.io/docs/configuration/acme/dns01/>): external-dns and both egress policies are AWS-only. `git grep -il route53 -- payload/ scripts/` lists every file, prompts included.

> [!TIP]
>
> Use `letsencrypt-staging` as `issuerRef` in `certificates.yaml` while iterating: production allows 5 duplicate certificates a week, which a broken solver exhausts in minutes.

## 5\. Describe your hardware

Edit `ansible/inventory.yaml`; every variable is in the [Quickstart table](<https://homelab.wlkr.ch/quickstart/index.md#setup>). Pick `control_plane_vip` on the nodes' subnet, outside DHCP and the LoadBalancer pools; give each host `ansible_host` and `mac_address` with a DHCP reservation — see [Quickstart → Other requirements](<https://homelab.wlkr.ch/quickstart/index.md#other-requirements>). The payload cannot read the inventory, so these files repeat it and must agree:

| File under `payload/platform/` | Setting | Must equal |
| --- | --- | --- |
| `kube-vip/daemonset.yaml` | `address`, `vip_interface` | `control_plane_vip`, `control_plane_vip_interface` |
| `cilium/values.yaml` | `k8sServiceHost`, a literal as Cilium replaces `kube-proxy`; see [Design Decisions → Cilium](<https://homelab.wlkr.ch/architecture/decisions/index.md#cilium-as-cni-replacing-kube-proxy>) | `control_plane_vip` |
| `cilium/values.yaml` | `devices`, the interface prefix Cilium binds to | the nodes' NIC name; `ip -br link` on a live Linux booted there shows it |
| `cilium/bgp.yaml` | peer and ASNs; see [Cilium](<https://homelab.wlkr.ch/platform/cilium/index.md#configuration>) | `router_ip`, `router_asn`, `cluster_asn` |
| `kubelet-csr-approver/application.yaml` | `providerRegex`, `providerIpPrefixes`: your node names and subnet, or every kubelet certificate is denied; see [metrics-server](<https://homelab.wlkr.ch/platform/metrics-server/index.md#verifying-the-kubelet-instead-of-trusting-it>) | host names, subnet |

A `kube-vip` mismatch fails only at the first sync, when the DaemonSet replaces the static pods.

Two more places carry the author's network and mail:

- `git grep -nE '10\.[0-9]+\.[0-9]+\.[0-9]+' -- payload/` lists address literals, among them the etcd peers in the [host firewall](<https://homelab.wlkr.ch/platform/security-policies/index.md#host-firewall>) and the subnets Tetragon treats as internal.
- The mail relay is `smtp_smarthost` in `payload/platform/monitoring/alertmanager-config.yaml` and a `toFQDNs` entry in `network-policies/monitoring.yaml` — see [Alerting](<https://homelab.wlkr.ch/platform/monitoring/index.md#alerting>).

## 6\. Backups

The etcd, OpenBao and Velero backups write to three NAS S3 buckets, see [NAS buckets](<https://homelab.wlkr.ch/operations/backups/index.md#nas-buckets>). The supported fork path is another S3 service: HTTPS with a trusted certificate (the uploader rejects `http://`), path-style addressing, buckets `backup-etcd`, `backup-openbao` and `backup-velero`, and a key pair per bucket without bucket management. Removing the writers is unsupported: Velero's schedules target `nas`, and nothing else keeps a copy off the cluster.

| Change | Under `payload/platform/` |
| --- | --- |
| `S3_ENDPOINT`, `AWS_DEFAULT_REGION` | `backup/nas-credentials.yaml` |
| Velero `nas` location `s3Url`, `region` | `velero/application.yaml` |
| Egress host and port in two policies | `security/network-policies/backup.yaml` |

Answer the `NAS_*` prompts in `scripts/bao-secrets.sh`; skip with `WRITE_NAS_*=0` only if `backup/nas-*` hold keys. The alerts need no change. Follow [NAS buckets](<https://homelab.wlkr.ch/operations/backups/index.md#nas-buckets>) steps 2–5. Its TrueNAS parts (datasets, ZFS snapshots, Cloud Sync) have no generic equivalent; arrange your own frozen copy.

## 7\. Provisioning access

The SSH key in [Quickstart → Other requirements](<https://homelab.wlkr.ch/quickstart/index.md#other-requirements>) is the only way into the nodes: no password, console login or rescue path short of reprovisioning.

## 8\. The documentation site

To publish a copy, set `site_url`, `repo_url`, `repo_name`, `copyright` and [`federated_search`](<https://homelab.wlkr.ch/development/site-search/index.md#configuration>) in `zensical.toml` and your domain in `docs/CNAME` (or delete it); `docs.yaml` publishes to GitHub Pages. Otherwise delete `.github/workflows/docs.yaml`.

## Parts tied to the author's accounts

| Component | Why | Read |
| --- | --- | --- |
| `arc-controller`, `arc-runners` | `githubConfigUrl` names the author's repository; the runners register with a GitHub App installed there | [GitHub runners](<https://homelab.wlkr.ch/platform/github-runners/index.md#github-app>) |
| `argocd-projects` | `sourceRepos` lists the author's chart registries | [ArgoCD → Projects](<https://homelab.wlkr.ch/platform/argocd/index.md#projects>) |
| Claude agents | `security/claude-agent-rbac.yaml`, the SSH listener and an Argo CD account serve the author's sessions | [Agent RBAC](<https://homelab.wlkr.ch/platform/security-policies/index.md#agent-rbac>) |
| Repository settings | `.github/CODEOWNERS`, `reviewers` and the `renovate.json` preset name the author's account | [Maintenance](<https://homelab.wlkr.ch/development/maintenance/index.md>) |

To drop a component, delete its directory under `payload/platform/`, the lines `git grep -n <namespace> -- payload/` lists for its namespaces, and its path in `scripts/bao-secrets.sh` as in [Quickstart step 11](<https://homelab.wlkr.ch/quickstart/index.md#setup>).
