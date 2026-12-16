# Updates & Upgrades

Flatcar and the Kubernetes sysext stage updates for reboot. Kubeadm upgrades the control plane separately.

## OS updates

Flatcar downloads OS updates to its passive A/B partition. `locksmithd` is masked; `flatcar-reboot-sentinel.timer` detects the update and [Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) drains and reboots the node.

The alerts in `payload/platform/monitoring/node-update-rules.yaml` watch that this happens, because Trivy scans containers and not the host: `NodeRebootPending` when a node carries the marker too long, `NodeOsVersionDrift` and `NodeKubeletVersionDrift` when the nodes disagree, and `ControlPlaneVersionLag` when the kubelets run a version no API server runs.

```bash
make os-release uptime
ssh core@<node> systemctl status update-engine --no-pager
```

## Kubernetes

Kubernetes is a [systemd sysext](<https://homelab.wlkr.ch/concepts/index.md#systemd-sysexts>). `systemd-sysupdate` signals Kured after fetching a sysext. Containerd updates with Flatcar.

### Nodes are pinned to a minor series

`ansible/templates/sysupdate_kubernetes.conf.j2` takes the inventory's minor and allows patch releases only. A floating pin could put a kubelet ahead of an API server.

```bash
ssh core@<node> 'ls -l /etc/extensions/ /opt/extensions/kubernetes/'
ssh core@<node> cat /etc/sysupdate.kubernetes.d/kubernetes.conf   # confirm the MatchPattern is pinned
```

### Patch releases

A patch sysext swaps only kubelet and kubeadm. The control-plane static pods keep their images until kubeadm moves them; workers Kured reboots first run the newer kubelet meanwhile, which the skew policy allows within a minor.

1. Wait until every control plane reports the new kubelet.

   ```bash
   kubectl get nodes -l node-role.kubernetes.io/control-plane
   ```
2. Upgrade the control plane. `ansible/playbooks/kube-upgrade.yaml` refuses a minor or a control plane still on the old sysext, runs `upgrade apply` on the first node ahead of the version stored in `kubeadm-config`, `upgrade node` on the rest, and renews the control-plane certificates on the way.

   ```bash
   make kube-upgrade
   ```
3. `kubectl version` must report the new server. Merge Renovate's `kubernetes_version` bump, or a new node joins on the old patch.

## Upgrading a minor version deliberately

Use the next minor's inventory revision throughout. Read its release notes; require healthy etcd membership/quorum, Ready nodes, Ceph `HEALTH_OK` and healthy workloads before and after each node. Serialize rollout commands.

1. Render activation configs and stage the verified sysext and matching kubeadm on every node. If staging fails, the active sysext stays intact.

   ```bash
   make download && make kube-stage
   ```
2. Run staged kubeadm on the first control plane (`apply`), then the others in inventory order (`node`), one at a time. The kubelet stays on the previous minor. The playbook tests every API endpoint directly, including etcd readiness, before and after. If interrupted, inspect kubeadm's output and backups, recover API/etcd health if needed, and rerun the same node. Leave the pending marker until kubeadm succeeds.

   ```bash
   make kube-upgrade LIMIT=<control-plane> ALLOW_MINOR=1
   ```
3. When **every** API server runs the target, activate each control plane through [Kured](<https://homelab.wlkr.ch/operations/nodes/index.md#rebooting-a-node>). The reset switches the link and patch pin using the verified image already on disk. Require `Ready`, the expected kubelet minor and clean [drift](<https://homelab.wlkr.ch/operations/nodes/index.md#configuration-drift>) before continuing.

   ```bash
   make kube-activate LIMIT=<control-plane>
   ```
4. On each worker, run staged kubeadm and activate. Recheck the cluster before proceeding to the next worker.

   ```bash
   make kube-upgrade LIMIT=<worker> ALLOW_MINOR=1
   make kube-activate LIMIT=<worker>
   ```

For the [disposable HA drill](<https://github.com/JanWelker/homelab/issues/1879>), record each direct API and kubelet version before and after each step. Test unavailable artifacts, early activation refusal, interrupted kubeadm and retry; check etcd quorum and Argo CD. Keep the prior sysext for node recovery; a kubelet rollback does not downgrade the API servers.

> [!NOTE]
>
> Renovate keeps `kubernetes_version`, `flatcar_version` and `syslinux_version` current in `ansible/inventory.yaml`; which bumps automerge is in [Automerge policy](<https://homelab.wlkr.ch/development/maintenance/index.md#automerge-policy>).

## Platform components

Everything in `payload/`, ArgoCD included, is upgraded by ArgoCD when a Renovate bump merges. Cilium, the Gateway API CRDs and ArgoCD are installed from the same `targetRevision` before ArgoCD exists — see [Version pins](<https://homelab.wlkr.ch/architecture/gitops/index.md#version-pins>).

## Control-plane certificates

kubeadm issues the control-plane certificates for one year and renews them only during `kubeadm upgrade`, so a year without a [patch](<#patch-releases>) or [minor](<#upgrading-a-minor-version-deliberately>) upgrade takes the API servers, the etcd peers and the front proxy down together. The kubelet certificates are the exception: the serving certificate is rotated through [kubelet-csr-approver](<https://homelab.wlkr.ch/platform/metrics-server/index.md>) and the client certificate by the kubelet itself.

`payload/platform/monitoring/control-plane-certificate-rules.yaml` warns thirty days ahead on the client certificates the API server sees, which kubeadm issues together with the serving ones; the chart's own `KubeClientCertificateExpiration` takes over at seven days and one day. Without an upgrade in the year, renew them when the alert fires:

1. Renew on every control plane in turn; the playbook prints the new expiry, leaves the CA alone and sets the sentinel, so [Kured](<https://homelab.wlkr.ch/operations/nodes/index.md#rebooting-a-node>) restarts the static pods one node at a time.

   ```bash
   make kube-certs
   ```
2. After Kured reboots the control plane, refresh and test the admin kubeconfig.

   ```bash
   make kubeconfig && kubectl --kubeconfig output/kubeconfig version
   ```
