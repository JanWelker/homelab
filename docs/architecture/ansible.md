---
description: "Ansible playbooks that generate node configuration, download artifacts, and retrieve the cluster kubeconfig."
---

# Ansible Configuration

Ignition applies a node's configuration, not Ansible: Ansible renders the
Ignition configs on the deployment host — the one the PXE environment
[runs to install](boot-process.md#3-install-bootstrap), the node config, and a
reprovision variant — and Ignition applies them on a first boot. The exceptions
are `reprovision.yaml`, which stages the reset on the node, and `config.yaml`,
which runs a script on a control plane. A change under
`ansible/` reaches a running node by a
[reprovision](../operations/nodes.md#reprovisioning-a-node). The directory
layout is in [Repository layout](index.md#repository-layout).

## Inventory

`ansible/inventory.yaml` is the single source of truth for the machines; every
generated artifact comes from it, and the values are baked into the output
rather than read at boot. The variables are described in
[Quickstart step 2](../quickstart.md#setup). `k8s_nodes` is the parent of
`control_plane` and `workers` and carries `ansible_user` and the SSH options;
each playbook's `hosts:` line says what it targets.

!!! warning "Every edit needs a regeneration, and some need two"
    `make config` re-renders the Ignition configs, PXE menus and router config from the inventory; `make download` fetches what `flatcar_channel`, `flatcar_version`, `syslinux_version` and `kubernetes_version` name. The Flatcar, Kubernetes and kube-vip versions are rendered into the configs too, so a version bump needs `make artifacts`, which runs both. Which target reads which variable is in the [Quickstart table](../quickstart.md#setup). An edit followed by neither changes nothing at all, silently.

`bootstrap_cluster` and `kube_vip_version` are in the
[Quickstart table](../quickstart.md#setup); a rebuilt node that ran
`kubeadm init` would start a second cluster on the same VIP — see
[Rebuilding a node](../operations/nodes.md#rebuilding-or-repartitioning-a-node).

## Playbooks

| Playbook | Does |
| --- | --- |
| `config.yaml` | Generates the bootstrap token, certificate key, etcd encryption keys and each node's SSH host key into `output/credentials/` (mode `0700`), and `output/known_hosts` from the host keys; renders the Ignition configs via Butane into `output/http` (mode `0600`, the node config first: the installer config pins its sha512) and the reprovision configs with each node's checksum into `output/reprovision`, the per-MAC PXE menus into `output/tftp/pxelinux.cfg/`, the router's FRR config into `output/router/frr-bgp.conf`, and a kubeadm config copy into `output/tmp/` |
| `download.yaml` | Fetches the Flatcar kernel, initrd and OS image, checked against the `.DIGESTS.asc` that `gpgv` verifies; the Kubernetes sysext; and the syslinux files, checked against `sha256sums.asc`. The signing keys are trusted through fingerprints pinned in the playbook |
| `reinstall.yaml` | Rewrites `DEFAULT`: `make reinstall` arms and `make reinstall-cancel` disarms, both taking `LIMIT=<host>`. Arming refuses while `bootstrap_cluster` is `true` and the API VIP answers, or when an [endpoint name](../operations/control-plane-vip.md#endpoint-name) differs from the published one. See [Switching back to local boot](boot-process.md#switching-back-to-local-boot) |
| `reprovision.yaml` | `make reprovision LIMIT=<host>`: stages [`flatcar-reset`](../operations/nodes.md#reprovisioning-a-node) with its reprovision config and sets Kured's sentinel |
| `kube-upgrade.yaml` | `make kube-upgrade`: [`kubeadm upgrade`](../operations/upgrades.md#kubernetes) after a new sysext |
| `kube-certs.yaml` | `make kube-certs`: [certificate renewal](../operations/upgrades.md#control-plane-certificates) |
| `selinux-canary.yaml` | Trials SELinux enforcement on one worker (`--limit <worker>`), run by hand — see [Security Profiles Operator](../platform/security-profiles-operator.md) |
| `kubeconfig.yaml` | Copies the admin kubeconfig over SSH to `output/kubeconfig`, mode `0600`, with the VIP as its `server` |

`config.yaml` is safe to re-run: the `password` lookup reads an existing
credential file back, so the encryption key every control-plane node shares
stays the one etcd's Secrets were encrypted with.

`config.yaml` renews the join credentials on the first control-plane host
that answers with a running cluster, so the node being
[replaced](../operations/nodes.md#replacing-a-failed-node) may be any of them;
it fails when none answers while `output/kubeconfig` exists, since a node
booted then could not join, and skips the renewal only before the first
bootstrap.

`kubeconfig.yaml` targets `control_plane[0]` with no fallback; if it is down,
copy `/etc/kubernetes/admin.conf` off another control plane by hand. Keep a
copy off the cluster: it is the credential you want when the web UIs are
unreachable.
