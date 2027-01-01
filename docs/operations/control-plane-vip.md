---
description: "The kube-vip virtual IP that fronts the API servers, how it is wired and how to check it."
---

# Control Plane VIP

The API server is reached through a virtual IP held by
[kube-vip](https://kube-vip.io/), not through one named node: the
control-plane node that wins the leader election answers on `control_plane_vip`
from `ansible/inventory.yaml`, and another takes over if it goes away. The
address is fixed at `kubeadm init` — see
[Known Limitations](../architecture/limitations.md).

## How it is wired

| Piece | Where |
| --- | --- |
| VIP address and interface | `control_plane_vip`, `control_plane_vip_interface` in `ansible/inventory.yaml` |
| Bootstrap static pod | Written by Ignition to `/etc/kubernetes/manifests/kube-vip.yaml` at `kube_vip_version`, because it must run before `kubeadm init` writes the endpoint into the certificates |
| Running kube-vip | DaemonSet in `payload/platform/kube-vip/`, synced by ArgoCD; its image is tracked by Renovate |
| Cluster endpoint | `controlPlaneEndpoint` in the generated kubeadm config, and every `kubeadm join`, from `control_plane_endpoint_host` in `ansible/inventory.yaml` |
| Cilium's API address | `k8sServiceHost` in `payload/platform/cilium/values.yaml` |
| Kubelet node address | `--node-ip` in the kubelet drop-in of `ansible/templates/butane_node_config.yaml.j2`, so the kubelet never reports the VIP on the leader's interface as InternalIP |

kube-vip runs in ARP mode with leader election, advertising a `/32`, with
`svc_enable: "false"`: LoadBalancer services belong to Cilium's L2
announcements, and two components answering ARP for one range fail
intermittently, by host.

## Design

The static pod is only the bootstrap: once ArgoCD syncs
`payload/platform/kube-vip/`, a DaemonSet takes over, so upgrading kube-vip is
a merged PR, not a file rewritten on each node. The chart is not used: it has
no hook for the `adopt` init container below. A DaemonSet can hold the VIP
because the control-plane kubelets use their own node's API server (`server:`
in `/etc/kubernetes/kubelet.conf`) and so does kube-vip
(`KUBERNETES_SERVICE_HOST` is the host IP, in the certificate SANs), so both
start after a full power loss without the VIP or Cilium. `kube_vip_version` is
therefore the bootstrap version only, and the VIP settings in the inventory and
`daemonset.yaml` must be kept in step. kube-vip's ServiceAccount may only get
and update its own Lease, and the Application does not prune and its objects
carry `Delete=false`, because removing them takes the API away from the
workers and from every kubeconfig.

### The handover

| Detail | Why |
| --- | --- |
| `pull` init container | Fetches the kube-vip image first, so the gap between old and new process has no registry round trip. Keep its image in step with the main container |
| `adopt` init container | Deletes the static manifest and waits for the static kube-vip to release `:2112`; both use the node name as leader identity and the same `plndr-cp-lock` Lease, so they must never run side by side |
| `/etc/kubernetes/manifests` mounted as a directory | A hostPath mounted as a single file is a bind mount and cannot be removed |
| Timeout in `adopt` | Giving up leaves a visible stuck `Init` rather than a second kube-vip on the port |
| `maxUnavailable: 1`, no surge | An old and a new pod would fight over `:2112` and the lease |
| Tolerates every taint | A NotReady or pressured control-plane node is when the VIP has to move |
| Capabilities identical to the static pod | The first sync replaces all three at once; untested hardening takes the VIP down everywhere |
| Liveness probe on `/metrics` | Every kube-vip serves it, leader or not, so a hung Lease holder is restarted, not left holding a dead VIP; the long failure window keeps a slow API server from recycling a healthy pod |

### The `adopt` trade-off

`adopt` and its writable hostPath stay: they do nothing on an adopted node,
but a reinstalled control plane gets the static manifest back from Ignition and
needs adoption again, or two kube-vips contend for the VIP. The cost is a
container on every pod start that can delete the static pod manifests, limited
to the pinned image.

!!! danger "If the DaemonSet pods do not come up"
    The static manifests are gone, so nothing holds the VIP, and every kubeconfig and Cilium's `k8sServiceHost` point at it. Running pods keep their networking, but no Cilium agent sees the API server.

To bring the VIP back:

1. Point `kubectl` at a control-plane node's `ansible_host` from `ansible/inventory.yaml`, with `--server https://<address>:6443`.
2. Copy the Pod under `inline: |` of the `/etc/kubernetes/manifests/kube-vip.yaml` file in `ansible/templates/butane_node_config.yaml.j2`, dedented, into `kube-vip.yaml`, and fill its three `{{ }}` values from `kube_vip_version`, `control_plane_vip` and `control_plane_vip_interface` in the inventory. `make config` only embeds it in the Ignition configs.
3. Write it onto one control-plane node; the VIP answers again.

    ```bash
    scp kube-vip.yaml core@<node>:/tmp/kube-vip.yaml
    ssh core@<node> sudo install -m 0644 /tmp/kube-vip.yaml /etc/kubernetes/manifests/kube-vip.yaml
    ```

4. Read the DaemonSet's log and fix it in Git. The file holds the VIP only while the broken pod merely restarts; a recreated pod makes `adopt` remove it again.

    ```bash
    kubectl -n kube-system logs ds/kube-vip -c kube-vip
    ```

!!! note
    Since Kubernetes 1.29, `admin.conf` is not usable until `kubeadm init` finishes, so the bootstrap unit points kube-vip's `hostPath` at `super-admin.conf` during init and moves it back afterwards. Inside the container the file stays at `/etc/kubernetes/admin.conf`.

## Endpoint name

A new build can use a DNS name as `controlPlaneEndpoint`, so moving the VIP
later does not mean rewriting every node's kubeconfig; `certSANs` still needs
regenerating. The running cluster keeps the bare VIP: there is no migration,
because its certificates and stored configuration do not carry a name.

| Piece | With a name | Why |
| --- | --- | --- |
| `/etc/hosts` from Ignition, every node | Resolves the name to the VIP | The API endpoint must not depend on LAN DNS |
| `apiServer.certSANs` | Holds the VIP | Cilium's `k8sServiceHost` and `make kubeconfig` keep using the VIP |
| `make kubeconfig` | Writes the VIP as `server` | Only the nodes resolve the name |
| `make config`, `make reinstall` | Refuse a name the answering cluster does not publish | A node rendered with it fails certificate verification on join, after its disk is wiped |

To build with a name:

1. Set `control_plane_endpoint_host` in `ansible/inventory.yaml` to the name,
   before the first `make config` of the build, and keep it there.

    ```yaml
    control_plane_endpoint_host: k8s-api.<lan domain>
    ```

2. Continue with the [Quickstart](../quickstart.md); everything else follows
   from that variable.

Once the first control plane is up, check the cluster agrees.

```bash
kubectl -n kube-public get configmap cluster-info -o jsonpath='{.data.kubeconfig}' | grep server
```

## Choosing the address

A free address on the nodes' subnet, outside any DHCP range and the Cilium
LoadBalancer pools. Nothing validates this: a collision leaves the API server
unreachable, or reachable only from some machines.

## Verifying

```bash
# which node currently holds the VIP
kubectl -n kube-system get lease plndr-cp-lock -o jsonpath='{.spec.holderIdentity}'; echo
kubectl -n kube-system get pods -l app.kubernetes.io/name=kube-vip -o wide

# the endpoint your kubeconfig actually uses
kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}'; echo
```

Test failover once: [reboot the leader](nodes.md#rebooting-a-node) and
confirm `kubectl` keeps working.
