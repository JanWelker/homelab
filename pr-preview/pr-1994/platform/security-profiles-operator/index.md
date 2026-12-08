# Security Profiles Operator

The [Security Profiles Operator](<https://github.com/kubernetes-sigs/security-profiles-operator>) (SPO) turns a `SelinuxProfile` object into a policy module on every node: a `spod` DaemonSet runs `selinuxd` beside the host's policy store, and a pod then uses `<profile>.process` as its `seLinuxOptions.type`. It carries the modules the nodes need to move from permissive to enforcing; their denials are in [Node hardening](<https://homelab.wlkr.ch/architecture/security/index.md#node-hardening>). It also installs a [seccomp profile](<#seccomp>); AppArmor and the log enricher are off.

## At a glance

|  |  |
| --- | --- |
| Namespace | `security-profiles-operator` |
| Depends on | [cert-manager](<https://homelab.wlkr.ch/platform/cert-manager/index.md>): the operator creates a self-signed Issuer and the webhook certificate itself |
| If it is down | No profile is installed or changed; modules already loaded stay loaded |
| Health check | `kubectl -n security-profiles-operator get spod,pods` |
| Files | [`payload/platform/security-profiles-operator/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/security-profiles-operator>), [`payload/platform/security/network-policies/security-profiles-operator.yaml`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/security/network-policies/security-profiles-operator.yaml>) |

## Configuration

| Setting | Why |
| --- | --- |
| `selinuxd-memory-request` in `admission-policies.yaml` | `selinuxd`'s fixed memory request at node-critical priority preempts pods on a full node; the policy lowers it at pod creation |
| `customTemplatesConfigMap` | The bundled templates do not load on Flatcar; see [Templates](<#templates>) |
| `selinux.options.deniedTypes` | Upstream's recommended kernel-memory types: profiles come from denials, so a logged kernel-memory access must not become a rule |
| `daemonUpdateStrategy` | A daemon that fails on Flatcar, which [upstream does not test](<#pitfalls>), stops the rollout at its first node |
| `selinuxdImage.default` | The chart's `el10` image, its digest tracked by its own Renovate manager: Flatcar matches none of the operator's OS patterns, and the default's RHEL 8 tooling fails there. `el10`'s SELinux tooling is newer than Flatcar's and `el9`'s older, the gap that broke RHEL 8's; its binaries need an x86-64-v3 CPU |
| Enricher, AppArmor, BPF recorder left off | Recording needs `auditd` and a log file the nodes do not have; the denials are in Loki |
| `replicaCount` | A second replica keeps a drain from stopping reconciliation |
| `resources` | Chart defaults, unmeasured; re-measure against the [2.5x rule](<https://homelab.wlkr.ch/platform/index.md#components>) once `SelinuxProfile` objects exist, since the manager caches every profile and pod |
| `enforce: privileged` on the namespace | `selinuxd` is privileged and mounts the host's SELinux directories; see [Pod Security](<https://homelab.wlkr.ch/platform/security-policies/index.md#pod-security-admission>) |
| Network policy | Operator, daemon and webhook only reach the API server; Prometheus scrapes the daemon's ServiceMonitor |

### Policy store

Flatcar's `/var/lib/selinux` is a symlink into the read-only `/usr`, where `selinuxd` cannot install anything. `selinux-policy-store.service` in `butane_node_config.yaml.j2` replaces it with a copy before the kubelet starts. After a Flatcar update it copies again but keeps the profiles' modules, at priorities Flatcar does not ship: `selinuxd`'s datastore survives the reboot and never reinstalls them. The `spod` init container rebuilds them against the new base.

### Templates

`selinuxd-templates.yaml` replaces the image's template set, which does not load on Flatcar: it names two Fedora attributes Flatcar lacks and a `proc_type` rule Flatcar's `neverallow` rules forbid. `base_container.cil` is generated from a node's own `container` module by the skill's `gen_base_template.py`, because Flatcar grants most of `container_t`'s rights to the type itself: a profile's type starts with all of them and adds its own. `flatcar_runtime.cil` lets the container runtime, which runs as `kernel_t` here, start an `spc_t` container that sets `no_new_privs`. The daemon reads the files once, so a change takes a new ConfigMap name. To test one, run the `el10` image's `semodule -n -i` against a copy of a node's `/var/lib/selinux` and `/etc/selinux`: `-n` builds without loading.

## Usage

A profile is one entry in `profiles.yaml`, written from the denials Loki holds by the `selinux-denials` skill, which also says when `spc_t` or a host-path label needs no profile.

1. Merge the profile and wait for `kubectl get selinuxprofile <name>` to show `Installed`.
2. Then set `seLinuxOptions.type: <name>.process` on the pod, in a second merge: a pod whose type a node does not know cannot start, and a container with its own type gets its own level and loses the pod's volumes.

### Seccomp

`runtime-default-log` in `seccomp-profiles.yaml` is the runtime's default profile with the log flag: the same refusals, each now a `SECCOMP` record in [Loki](<https://homelab.wlkr.ch/platform/logging/index.md>). A pod opts in with `localhostProfile: operator/runtime-default-log.json`, merged after the profile shows `Installed`. Authentik's server and worker and [Alloy](<https://homelab.wlkr.ch/platform/logging/index.md>) do.

- **Only for containers that drop every capability**: the runtime adds syscalls per capability, this copy has none.
- **It goes stale.** After a containerd update, regenerate it with the `selinux-denials` skill's `gen_seccomp_profile.py` from `.info.runtimeSpec.linux.seccomp` of such a container's `crictl inspect`.
- **A record names no pod**: match `subj`'s category pair with `ps -eZ`.
- **`clone3` is missing from Loki.** The profile refuses it so glibc falls back to `clone`, and [Alloy](<https://homelab.wlkr.ch/platform/logging/index.md>) drops those records. Every record stays in the node's journal:

  ```bash
  ssh core@<node> sudo journalctl _AUDIT_TYPE=1326 --since -1h
  ```

## Health check

| Check | Healthy |
| --- | --- |
| `kubectl -n security-profiles-operator get spod spod` | `STATE` is `RUNNING` |
| `kubectl -n security-profiles-operator get ds spod` | one pod per node, including the control planes |
| `kubectl get selinuxprofile,seccompprofile` | every profile `Installed` |

## Pitfalls

- **Two policy files.** `selinuxd` writes `policy.33`, the kernel's version, beside the shipped `policy.35`; a `semodule -B` with the host's tools rewrites only the latter, and the node then boots the stale one.
- **Upstream does not test it.** Its Flatcar end-to-end job runs with `E2E_TEST_SELINUX=false`.
- **A fresh node has no profiles** until its `spod` pod runs; whatever a node needs to boot belongs in the node template.
- **`keycreate: invalid argument` at sandbox creation**: the node's store lost a profile `selinuxd` records as installed; a new `spod` pod there reinstalls them all.
