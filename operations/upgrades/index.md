# Updates & Upgrades

OS updates and the Kubernetes sysext land their changes on disk and wait for a reboot; platform components need none. A node can be patch releases behind while reporting everything up to date.

## OS updates

Flatcar downloads OS updates in the background into the passive half of its A/B partition pair. `locksmithd` is masked in `ansible/templates/butane_node_config.yaml.j2`, because a reboot must drain the node first; `flatcar-reboot-sentinel.timer` polls `update_engine_client -status` and touches `/run/reboot-required` once an update is staged. [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) consumes that marker. To move sooner, see [Rebooting a node](<https://homelab.wlkr.ch/operations/nodes/index.md#rebooting-a-node>).

`payload/platform/monitoring/node-update-rules.yaml` alerts on a node that carries the marker too long and on nodes that disagree on OS, kubelet or control-plane version, because Trivy scans containers and not the host.

```bash
make os-release uptime
ssh core@<node> systemctl status update-engine --no-pager
```

## Kubernetes

Kubernetes is a [systemd sysext](<https://homelab.wlkr.ch/concepts/index.md#systemd-sysexts>). `systemd-sysupdate.timer` touches the same `/run/reboot-required` when a new image is fetched. containerd is part of the OS image and updates with it.

### Nodes are pinned to a minor series

The sysupdate config points at `https://extensions.flatcar.org/extensions/`, not the boot server, and its `MatchPattern` names the major.minor from `kubernetes_version` with only the patch left as the `@v` wildcard — see `ansible/templates/sysupdate_kubernetes.conf.j2`.

Patch releases inside the series are picked up automatically; the next minor is not, because an unattended minor jump leaves kubelets ahead of a control plane that refuses to talk to them: sysext-bakery's floating `kubernetes.conf` would stage it on whichever node checks first. A running node gets a new config by [reprovision](<https://homelab.wlkr.ch/operations/nodes/index.md#reprovisioning-a-node>).

```bash
ssh core@<node> 'ls -l /etc/extensions/ /opt/extensions/kubernetes/'
ssh core@<node> cat /etc/sysupdate.kubernetes.d/kubernetes.conf   # confirm the MatchPattern is pinned
```

### Patch releases

A patch sysext swaps only kubelet and kubeadm. The control-plane static pods keep their images until kubeadm moves them; workers Kured reboots first run the newer kubelet meanwhile, which the skew policy allows.

1. Wait until every control plane reports the new kubelet.

   ```bash
   kubectl get nodes -l node-role.kubernetes.io/control-plane
   ```
2. Upgrade the control plane. `ansible/playbooks/kube-upgrade.yaml` refuses a minor or a control plane still on the old sysext, runs `upgrade apply` on the first node ahead of the version in `kubeadm-config`, `upgrade node` on the rest, and renews the control-plane certificates on the way.

   ```bash
   make kube-upgrade
   ```
3. `kubectl version` must report the new server. Merge Renovate's `kubernetes_version` bump, or a new node joins on the old patch.

## Upgrading a minor version deliberately

**kubeadm allows one minor at a time.** Each pass through this procedure moves one, with its release notes read; a newly provisioned node installs `kubernetes_version` directly.

The order is upstream's: the first control plane, the other control planes, then the workers, because a kubelet may run older than the API server but never newer. The new sysupdate config goes to one node at a time, since Kured reboots in no set order.

1. Update `kubernetes_version` in `ansible/inventory.yaml`, and `kubernetes_sha256` beside it to the new image's: `make download` refuses a file that does not match.
2. Fetch the new sysext and regenerate the configs, including each node's `-reprovision-minor` variant.

   ```bash
   make download && make config
   ```
3. Reprovision the first control plane with `ALLOW_MINOR=1`: Ignition writes the new minor's sysext and sysupdate config in place of the old ones.

   ```bash
   make reprovision LIMIT=<node> ALLOW_MINOR=1
   ```
4. Let [Kured](<https://homelab.wlkr.ch/operations/nodes/index.md#rebooting-a-node>) reboot it. It must come back `Ready` on the new kubelet and `current` in `make node-drift`; stop otherwise.

   ```bash
   kubectl get node <node> -w
   ```
5. Upgrade it: `kubeadm upgrade apply` on the first control plane, `upgrade node`, which follows the stored version, on the rest. Both skip the `kube-proxy` and CoreDNS addons and apply ignores its CoreDNS checks: Cilium and [Argo CD](<https://homelab.wlkr.ch/platform/coredns/index.md>) own them.

   ```bash
   make kube-upgrade LIMIT=<node> ALLOW_MINOR=1
   kubectl version    # after the first control plane: the new server version
   ```
6. Each other control plane: steps 3 to 5. Each worker: steps 3 and 4, then `make kube-upgrade LIMIT=<worker>`, where only the playbook's third play applies, refreshing the kubelet configuration. Each node must be `Ready` before the next.

> [!NOTE]
>
> Renovate keeps `kubernetes_version`, `flatcar_version` and `syslinux_version` current; what automerges is in [Automerge policy](<https://homelab.wlkr.ch/development/maintenance/index.md#automerge-policy>).

## Platform components

ArgoCD upgrades everything in `payload/`, itself included, when a Renovate bump merges; see [Version pins](<https://homelab.wlkr.ch/architecture/gitops/index.md#version-pins>).

## Control-plane certificates

kubeadm issues the control-plane certificates for one year and renews them only during `kubeadm upgrade`, so a year without a [patch](<#patch-releases>) or [minor](<#upgrading-a-minor-version-deliberately>) upgrade takes the API servers, the etcd peers and the front proxy down together. The kubelet certificates rotate themselves (the serving one through [kubelet-csr-approver](<https://homelab.wlkr.ch/platform/metrics-server/index.md>)).

`payload/platform/monitoring/control-plane-certificate-rules.yaml` warns ahead on the client certificates the API server sees, which kubeadm issues with the serving ones; the chart's `KubeClientCertificateExpiration` takes over later. Without an upgrade in the year, renew when the alert fires:

1. Renew on every control plane in turn; the playbook prints the new expiry, leaves the CA alone and sets the sentinel, so [Kured](<https://homelab.wlkr.ch/operations/nodes/index.md#rebooting-a-node>) restarts the static pods one node at a time.

   ```bash
   make kube-certs
   ```
2. After Kured has rebooted the last control plane, refresh the admin kubeconfig: `admin.conf` was renewed too, and `output/kubeconfig` carries the old client certificate.

   ```bash
   make kubeconfig
   ```

### Already expired

Kured needs the API server, so nothing restarts the static pods. `make kube-certs` still renews over SSH, but [upstream](<https://kubernetes.io/docs/tasks/administer-cluster/kubeadm/kubeadm-certs/#manual-certificate-renewal>) then requires restarting them. The order and recovery gates are unrehearsed ([\#1879](<https://github.com/JanWelker/homelab/issues/1879>)).

1. Renew.

   ```bash
   make kube-certs
   ```
2. Follow upstream's static-pod restart guidance. Inspect locally: `readyz` cannot pass without etcd quorum. A failed restart alone does not justify restoring etcd.

   ```bash
   ssh core@<node> 'sudo crictl ps -a --name "etcd|kube-apiserver"'
   ```
3. Once the API answers, refresh the kubeconfig.

   ```bash
   make kubeconfig
   kubectl get nodes
   ```
