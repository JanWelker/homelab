# Node Lifecycle

> [!CAUTION]
>
> **Two of these destroy data and two do not**
>
> [Rebooting](<#rebooting-a-node>) and [adding](<#adding-a-node>) are routine. [Replacing](<#replacing-a-failed-node>) destroys one node's OSD; [rebuilding](<#rebuilding-or-repartitioning-a-node>) destroys its disk, and doing it to every node in turn destroys every replica.

## Rebooting a node

[Kured](<https://homelab.wlkr.ch/platform/kured/index.md>) does every reboot: its lock serializes drains, and it needs fresh maintenance readiness and clear blocking alerts. A hand reboot skips both, so it is kept for a node being wiped or dead. The node boots from disk without the boot server and keeps `/etc/kubernetes`, `/var/lib/etcd` and `/var/lib/rook`; a `make config` change needs a [reprovision](<#reprovisioning-a-node>).

1. Set the sentinel; Kured acts at its next `period`.

   ```bash
   make reboot-all LIMIT=<node>
   ```
2. Watch it cordon, reboot and uncordon the node.

   ```bash
   kubectl get node <node> -w
   kubectl -n kured logs -l app.kubernetes.io/name=kured --tail=50 -f
   ```

   Done when the node is `Ready` without `SchedulingDisabled`. Never cordoned: [check Kured's gate](<https://homelab.wlkr.ch/platform/kured/index.md#health-check>), not a hand reboot. A drain failing on a `<name>-db-<n>` pod's disruption budget is a CloudNativePG cluster with its budget still on — see [the contract](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#the-contract>).
3. If the node hosted an OpenBao replica, confirm it [unsealed itself](<https://homelab.wlkr.ch/platform/openbao/index.md#a-sealed-replica>).

   ```bash
   kubectl -n openbao get pods -L openbao-sealed    # false on every row
   ```

### Rolling out to several nodes

Go worker canary first, observed through a workload cycle, then the other workers, then the control planes; a Kubernetes minor has [its own order](<https://homelab.wlkr.ch/operations/upgrades/index.md#upgrading-a-minor-version-deliberately>). Before each node, repeat steps 2 to 5 of [After a power loss](<#after-a-power-loss>), with no Ceph backfill, healthy databases (`kubectl get clusters.postgresql.cnpg.io -A`) and clear [Kured gates](<https://homelab.wlkr.ch/platform/kured/index.md#health-check>). A stuck lock: [Kured recovery](<https://homelab.wlkr.ch/platform/kured/index.md#lost-or-stuck-lock>).

## After a power loss

The nodes boot network-first, so the PXE menus decide every boot.

1. Before starting the boot server, confirm every menu says `localboot`. Disarm or [remove obsolete menus](<https://homelab.wlkr.ch/architecture/boot-process/index.md#switching-back-to-local-boot>).

   ```bash
   grep -H '^DEFAULT' output/tftp/pxelinux.cfg/01-*
   make reinstall-cancel    # if any says install
   ```
2. Wait for every node to report `Ready`, control planes first.

   ```bash
   kubectl get nodes -w
   ```
3. Wait for Ceph's `HEALTH_OK`.

   ```bash
   kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph status
   ```
4. Confirm every OpenBao replica [unsealed itself](<https://homelab.wlkr.ch/platform/openbao/index.md#a-sealed-replica>).

   ```bash
   kubectl -n openbao get pods -L openbao-sealed    # false on every row
   ```
5. Wait for every Application to be `Synced` and `Healthy`; failed syncs [retry](<https://homelab.wlkr.ch/architecture/gitops/index.md#sync-policy>).

   ```bash
   kubectl -n argocd get applications
   ```

## Adding a node

1. Compare `kubernetes_version` in `ansible/inventory.yaml` with `kubectl version`: `kubeadm join` refuses a kubelet newer than the API server, so a merged minor is [walked onto the cluster](<https://homelab.wlkr.ch/operations/upgrades/index.md#upgrading-a-minor-version-deliberately>) first. Then add the host and serve the boot files.

   ```bash
   make config
   make serve    # stays in the foreground: use a second terminal
   ```

   In the same commit, add the node to `providerRegex` in `payload/platform/kubelet-csr-approver/application.yaml` and let it sync first, or its kubelet certificate is denied and it [drops out of `kubectl top`](<https://homelab.wlkr.ch/platform/metrics-server/index.md#pitfalls>).

   Against a running cluster, `make config` also [renews the join credentials](<https://homelab.wlkr.ch/architecture/ansible/index.md#playbooks>) for a [limited window](<https://homelab.wlkr.ch/architecture/boot-process/index.md#switching-back-to-local-boot>) (`ansible/templates/renew_join_credentials.sh.j2`).
2. Arm the node, or it never installs: the generated menu defaults to the local disk, per [Switching back to local boot](<https://homelab.wlkr.ch/architecture/boot-process/index.md#switching-back-to-local-boot>).

   ```bash
   make reinstall LIMIT=<node>
   ```
3. Network-boot it within the join-credential window above, shorter for a **control-plane** node; `bootstrap-k8s.service` joins only while `/etc/kubernetes/kubelet.conf` is absent. Once the window has passed, run `make config` again, then retry the join on the node.

   ```bash
   ssh core@<node> sudo systemctl restart bootstrap-k8s
   ```

## Replacing a failed node

1. Remove it from the cluster; a dead node is the exception to [Kured](<#rebooting-a-node>).

   ```bash
   kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --force
   kubectl delete node <node>
   ```
2. For a worker, let Ceph re-replicate: with `useAllNodes: true` the OSD on that disk is gone for good; wait for `ceph status` to return to `HEALTH_OK`. Control planes run no OSD, so skip this for one.
3. If it was a control-plane node, remove its etcd member; a dead member still counts toward quorum.

   ```bash
   kubectl -n kube-system exec -it etcd-<healthy-node> -- etcdctl \
     --cacert /etc/kubernetes/pki/etcd/ca.crt \
     --cert /etc/kubernetes/pki/etcd/server.crt \
     --key /etc/kubernetes/pki/etcd/server.key \
     member list
   # then: member remove <id>
   ```
4. Update the inventory MAC and DHCP reservation, then [add it](<#adding-a-node>).

## Reprovisioning a node

A template change reaches a running node only this way, never by hand edit; `make node-drift` compares `/etc/node-config.sha256` on each node with a fresh render. `flatcar-reset` deletes the root filesystem except the state listed in `ansible/playbooks/vars/reprovision.yaml`, and Ignition writes the rest from the node's `-reprovision` config, which leaves out the disks and the bootstrap files: the node keeps its OSD and rejoins as itself — see [Design Decisions](<https://homelab.wlkr.ch/architecture/decisions/index.md#flatcar-reset-not-in-place-sync>). On a control plane, `kubeadm-reconcile.service` re-renders the API server, controller manager and scheduler from the template at the node's version, and the first control plane uploads the `kubeadm-config` that `kubeadm upgrade` reads; etcd's manifest is kept.

1. Stage it; the playbook refuses a minor the API server does not run and a keep list that misses etcd, kubelet or kubeadm state. `flatcar-reset --preview-keep` and `--backup` do nothing here: `/etc` cannot be unmounted.

   ```bash
   make reprovision LIMIT=<node>
   ```
2. Let [Kured](<#rebooting-a-node>) reboot it, one node at a time. It must come back `Ready` and `current` in `make node-drift`; stop otherwise.

## Rebuilding or repartitioning a node

The disk layout is applied at install only; [reprovisioning](<#reprovisioning-a-node>) leaves it alone. `rook-osd` is the last partition and deliberately raw: move its start by a sector, which any insert or resize above it does, and every OSD on that node is gone. Only the last partition can grow without a reinstall; `rook-osd` cannot shrink, as Ceph has written across it.

> [!CAUTION]
>
> **Wiping Ceph destroys database archives**
>
> Verify [direct NAS backups](<https://homelab.wlkr.ch/operations/backups/index.md#nas-buckets>) and their ZFS snapshots before wiping storage.

1. Verify [Velero coverage](<https://homelab.wlkr.ch/operations/backups/index.md#velero>). [Copy](<https://homelab.wlkr.ch/operations/backups/index.md#copying-the-backups-off-the-cluster>) required database archives separately and preserve unbacked PVC data.
2. Edit whatever needs editing under `ansible/`.
3. Regenerate and serve both Ignition configs.

   ```bash
   make config
   make serve    # foreground: use a second terminal
   ```
4. Drain the node by hand, not through [Kured](<#rebooting-a-node>). A **control-plane** node also leaves the cluster (steps 1 and 3 of [Replacing a failed node](<#replacing-a-failed-node>)), or it returns with an empty etcd kubeadm treats as joined.

   ```bash
   kubectl drain <node> --ignore-daemonsets --delete-emptydir-data
   ```
5. Arm the nodes you are rebuilding; the boot server disarms each once it has the image — see [Switching back to local boot](<https://homelab.wlkr.ch/architecture/boot-process/index.md#switching-back-to-local-boot>).

   ```bash
   make reinstall LIMIT=odin   # `make reinstall` alone asks, then arms every host
   ```

   Only [`bootstrap_cluster`](<https://homelab.wlkr.ch/architecture/ansible/index.md#inventory>) renders `kubeadm init`; arming refuses it while the VIP answers.
6. Network-boot the node. The installer wipes the disk, installs and reboots into the system, which runs `kubeadm`.
7. Leave the boot server up until the node is `Ready` (the sysext images are fetched from it on that first boot), then stop it.
8. For a worker, wait for `ceph status` to report `HEALTH_OK` before the next node: the OSD is new and backfills from the surviving replicas, and [`make storage-check`](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#is-storage-ready>) proves it took the disk.
