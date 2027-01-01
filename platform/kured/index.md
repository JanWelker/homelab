# Kured

[Kured](<https://kured.dev/>) applies the updates the nodes have staged. It watches every node for a sentinel file and, when it finds one, takes a cluster-wide lock, cordons and drains the node, reboots it and uncordons it when it is back. Flatcar's own `locksmithd` is masked because it reboots without draining, on a cluster where every node is a storage node.

## At a glance

|  |  |
| --- | --- |
| Namespace | `kured` |
| Depends on | [Prometheus](<https://homelab.wlkr.ch/platform/monitoring/index.md>) for maintenance checks and blocking alerts |
| If it is down | Nothing visible: staged OS and sysext updates never get applied |
| Health check | `kubectl -n kured logs -l app.kubernetes.io/name=kured --tail=50` |
| Files | [`payload/platform/kured/application.yaml`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/kured/application.yaml>); [`payload/platform/security/network-policies/kured.yaml`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/security/network-policies/kured.yaml>) for the Prometheus egress the alert gate needs |

## Configuration

An update stages on disk and signals it by touching `/run/reboot-required`, on tmpfs so a reboot clears it. `rebootSentinel` in `application.yaml` names the same file as `/var/run/reboot-required`, through the `/var/run` symlink.

| Mechanism | Stages | Signals by |
| --- | --- | --- |
| Flatcar OS (update-engine) | New image on the passive A/B partition | `flatcar-reboot-sentinel.timer` |
| Kubernetes sysext | New `.raw` under `/opt/extensions/kubernetes` | `systemd-sysupdate` drop-in |

```
flowchart TD
    OS["update-engine<br/>OS image on the passive partition"] --> SEN
    KUBE["systemd-sysupdate<br/>kubernetes sysext"] --> SEN

    SEN["/run/reboot-required<br/>sentinel, on tmpfs"] --> TICK{"Kured checks<br/>every period"}

    TICK -->|"no sentinel"| SLEEP["Nothing to do until<br/>an update stages one"]
    TICK -->|"sentinel present"| ALERT{"Fresh readiness and<br/>no blocking alerts?"}
    ALERT -->|"no"| HELD["Reboot deferred"]
    ALERT -->|"yes"| LOCK{"Cluster lock free?"}
    LOCK -->|"another node<br/>is rebooting"| TAINT["Taint PreferNoSchedule,<br/>wait for the lock"]
    LOCK -->|"acquired"| DRAIN["Cordon and drain"]
    DRAIN -->|"drain fails"| GIVEUP["No reboot: uncordon,<br/>release the lock, retry"]
    DRAIN -->|"drained"| BOOT["systemctl reboot;<br/>new partition and<br/>sysexts take effect"]
    BOOT --> UP["Node comes back,<br/>sentinel gone with tmpfs"]
    UP --> DONE["Uncordon, drop the annotation,<br/>release the lock after a delay"]

    style SEN stroke-width:3px
```

The reasoning behind the values in `application.yaml`:

| Setting | Why |
| --- | --- |
| No reboot window | Sentinels can trigger at any hour |
| `concurrency` and `lockReleaseDelay` | Kured checks readiness before acquiring the lock. On return it uncordons before the release delay; the delay alone never proves recovery. The lock has no TTL, so a lost holder needs operator recovery |
| `period` | How often each node checks its sentinel and retries a blocked reboot |
| `drainTimeout` and `forceReboot: false` | Allow a CloudNativePG switchover after `drainGracePeriod`; retry a failed drain instead of rebooting |
| `preferNoScheduleTaint` | A node pending reboot stops attracting pods about to be evicted again |
| `annotateNodes: true` | `kubectl get node -o yaml` shows why a node is cordoned |
| `VeleroBackupInProgress` | A restart fails running backups. The attempts/outcomes window in Velero's rule bounds the hold, and a backup in the first scrape interval may be missed |
| `alertFilterRegexp` with `alertFilterMatchOnly: true` | Only the listed firing names block. Keep `KuredMaintenanceNotReady` in that list |

The local `maintenance-gate` sidecar adds `KuredMaintenanceNotReady` only to Kured's `ALERTS` query. Ordinary paging rules retain their delays. The query blocks on absent or stale readiness, including stopped rule evaluation; Kured blocks on query errors. `maintenance-rules.yaml` requires sustained:

- All expected etcd members scraped, with a leader they can see and exactly one reported leader.
- Ceph `HEALTH_OK` and all known pools' placement groups active and clean.
- All expected OpenBao replicas Ready and unsealed, plus an unsealed active scrape.

Update the expected identities with changes to etcd membership or OpenBao replicas. Check [Prometheus placement](<https://homelab.wlkr.ch/platform/monitoring/index.md#prometheus-placement>) before rolling workers.

## Usage

To pause reboots, take the free lock by hand; the Flatcar timer recreates cleared sentinels.

```bash
kubectl -n kured annotate ds kured weave.works/kured-node-lock='{"nodeID":"manual"}'
kubectl -n kured annotate ds kured weave.works/kured-node-lock-    # release the manual lock
```

To reboot nodes on Kured's next pass:

```bash
make reboot-all LIMIT=<node>         # no LIMIT: all nodes
```

`NodeRebootPending` fires when a sentinel outlasts its rule's `for`. For the order to reboot several nodes in, see [Rolling out to several nodes](<https://homelab.wlkr.ch/operations/nodes/index.md#rolling-out-to-several-nodes>).

## Health check

```bash
kubectl -n kured get ds kured -o jsonpath='{.metadata.annotations.weave\.works/kured-node-lock}'
kubectl -n kured logs -l app.kubernetes.io/name=kured -c kured --tail=50
kubectl -n kured logs -l app.kubernetes.io/name=kured -c maintenance-gate --tail=50
kubectl -n monitoring port-forward svc/kube-prometheus-stack-prometheus 9090:9090
```

In Prometheus, query `kured_reboot_required == 1` for queued nodes, `kured:maintenance_check` for the failing component and `time() - timestamp(kured:maintenance_ready)` for the proof's age. A missing check means inspect scrape targets and the rule group, not assume health. A missing readiness sample with green checks means the recovery window is incomplete. For OpenBao, [a sealed replica](<https://homelab.wlkr.ch/platform/openbao/index.md#a-sealed-replica>); for storage, check `ceph status`; for etcd, check every endpoint's health. The gate's own rollout test is in [Kured maintenance gate rollout](<https://homelab.wlkr.ch/operations/rollout-checkpoints-2027-01-01/index.md#kured-maintenance-gate-rollout>).

## Recovery

### Lost or stuck lock

The lock has no TTL, so a holder that died mid-reboot blocks every other node.

1. Read the holder from the annotation in the [Health check](<#health-check>). It is `manual` only if you took it under [Usage](<#usage>).
2. Confirm the holder's reboot and cordon state are resolved: `Ready` and not `SchedulingDisabled` (`kubectl uncordon <node>` if the reboot finished), and every gate in the [Health check](<#health-check>) clear.
3. Release it with the annotation removal shown under [Usage](<#usage>). Kured then picks the next queued node at its next `period`.
