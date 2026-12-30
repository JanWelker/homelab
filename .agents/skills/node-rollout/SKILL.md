---
name: node-rollout
description: Plan or verify a Flatcar node change, reprovision, reboot or enforcement rollout. Use for Kured delays, stuck drains, return-to-service checks and Kubernetes upgrade ordering.
---

# Node rollout

Read `docs/operations/nodes.md` and `docs/platform/kured.md#usage` first.
Separate a request for status from an instruction to change a node. The
commands below are operator steps, run from the platform repository.

## Choose the procedure

| Intent | Procedure |
| --- | --- |
| Reboot, including control planes | `make reboot-all LIMIT=<node>` requests Kured. A reboot alone does not apply new Ignition data. |
| Apply a merged node template change | Check `make node-drift`. Review the keep list in `ansible/playbooks/vars/reprovision.yaml`: reprovision resets everything else on the root filesystem. `make reprovision LIMIT=<node>` stages the reset and requests Kured; don't request a second reboot. |
| Kubernetes update | Follow `docs/operations/upgrades.md`. For a minor, upgrade the first control plane, then the others, then workers. Never use the ordinary worker-first order here. |
| Disk replacement or repartitioning | Stop at `docs/operations/nodes.md#rebuilding-or-repartitioning-a-node`. `make reinstall` arms a disk wipe and needs a verified off-cluster copy. |

## One node at a time

1. For routine rollouts, choose a worker canary, observe it through the
   relevant workload cycle, then the remaining workers and finally the control
   planes. Respect any stop point the operator set.
2. Before each node, require the others Ready and schedulable, healthy etcd
   members, Ceph `HEALTH_OK` without backfill, healthy databases, and clear
   Kured gates. Check `kubectl get nodes` and `kubectl get clusters.postgresql.cnpg.io -A`.
   Note database primaries and OpenBao replicas on the node. Ask the operator
   for checks the current identity cannot perform.
3. Watch Kured cordon, drain, reboot and uncordon. For a blocked drain, inspect
   events and disruption budgets. A replicated database needs its PDB for
   switchover; check the single-instance exception and shutdown timings in
   `docs/platform/cloudnative-pg.md#the-contract`. Don't bypass the lock.
4. Require Ready, schedulable, recovered pods and the same health checks
   before proceeding. After reprovision, require Ignition and kubelet `current`
   and reconciliation `clear` in `make node-drift`.
   Verify the actual change and have the operator unseal restarted OpenBao
   replicas (`openbao-ops`). On failure, stop the rollout and follow the
   Kured recovery procedure.

Report each node's action, elapsed time, health, drift and the next node or
blocking condition. A scheduled reboot is not a completed reboot.
