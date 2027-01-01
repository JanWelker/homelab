---
name: node-rollout
description: Plan or verify a Flatcar node change, reprovision, reboot or enforcement rollout. Use for Kured delays, stuck drains, return-to-service checks and Kubernetes upgrade ordering.
---

# Node rollout

Read `docs/operations/nodes.md` and `docs/platform/kured.md#usage` first.
Kured recovery is `docs/platform/kured.md#recovery`.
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

1. Follow the order and the gates before and after each node in
   `docs/operations/nodes.md#rolling-out-to-several-nodes`, and require
   healthy etcd members too. Note database primaries and OpenBao replicas on
   the node. Respect any stop point the operator set, and ask the operator
   for checks the current identity cannot perform.
2. Watch Kured cordon, drain, reboot and uncordon. For a blocked drain, inspect
   events and disruption budgets. A replicated database needs its PDB for
   switchover; check the single-instance exception and shutdown timings in
   `docs/platform/cloudnative-pg.md#the-contract`. Don't bypass the lock.
3. Require Ready, schedulable, recovered pods and the same gates before
   proceeding. After reprovision, require `current` in `make node-drift`.
   Verify the actual change and that restarted OpenBao replicas
   unsealed themselves (`openbao-ops`). On failure, stop the rollout and follow
   `docs/platform/kured.md#lost-or-stuck-lock`.

Report each node's action, elapsed time, health, drift and the next node or
blocking condition. A scheduled reboot is not a completed reboot.
