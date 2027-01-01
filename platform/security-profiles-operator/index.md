# Security Profiles Operator

The [Security Profiles Operator](<https://github.com/kubernetes-sigs/security-profiles-operator>) installs SELinux modules and [seccomp profiles](<#seccomp>) on each node.

## At a glance

|  |  |
| --- | --- |
| Namespace | `security-profiles-operator` |
| Depends on | [cert-manager](<https://homelab.wlkr.ch/platform/cert-manager/index.md>): the operator creates its own Issuer and webhook certificate |
| If it is down | No profile is installed or changed; modules already loaded stay loaded |
| Health check | `kubectl -n security-profiles-operator get spod,pods` |
| Files | [`payload/platform/security-profiles-operator/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/security-profiles-operator>), [`payload/platform/security/network-policies/security-profiles-operator.yaml`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/security/network-policies/security-profiles-operator.yaml>) |

## Configuration

| Setting | Why |
| --- | --- |
| `selinuxd-memory-request` in `admission-policies.yaml` | `selinuxd`'s fixed memory request at node-critical priority preempts pods on a full node; the policy lowers it |
| `customTemplatesConfigMap` | The bundled templates do not load on Flatcar; see [Templates](<#templates>) |
| `selinux.options.deniedTypes` | A logged kernel-memory access must not become a rule |
| `daemonUpdateStrategy` | A daemon that fails on [untested Flatcar](<#pitfalls>) stops the rollout at its first node |
| `selinuxdImage.default` | Flatcar matches no OS pattern, the default's tooling fails and `el9`'s is older than Flatcar's; needs x86-64-v3. Renovate tracks the digest |
| Enricher, AppArmor, BPF recorder left off | Recording needs `auditd` and a log file the nodes lack; the denials are in Loki |
| `replicaCount` | A second replica keeps a drain from stopping reconciliation |
| `resources` | Chart defaults, unmeasured; the manager caches every profile and pod, so re-measure against the [2.5x rule](<https://homelab.wlkr.ch/platform/index.md#resource-sizing>) as profiles grow |
| `enforce: privileged` on the namespace | `selinuxd` is privileged and mounts the host's SELinux directories, see [Pod Security](<https://homelab.wlkr.ch/platform/security-policies/index.md#pod-security-admission>) |

### Policy store

Flatcar's `/var/lib/selinux` links into the read-only `/usr`, where `selinuxd` cannot install. `selinux-policy-store.service` in `butane_node_config.yaml.j2` replaces it with a copy before the kubelet starts. After a Flatcar update the copy keeps the profiles' modules, which `selinuxd` never reinstalls; the `spod` init container rebuilds them against the new base.

### Templates

`selinuxd-templates.yaml` replaces the image's template set, which names Fedora attributes Flatcar lacks and breaks its `neverallow` rules. `base_container.cil` is generated from a node's own `container` module by the skill's `gen_base_template.py`, because Flatcar grants most of `container_t`'s rights to the type itself. `flatcar_runtime.cil` lets the runtime, which runs as `kernel_t` here, start an `spc_t` container that sets `no_new_privs`. The daemon reads the files once: a change needs a new ConfigMap name. To test one, run the image's `semodule -n -i` against a copy of a node's `/var/lib/selinux` and `/etc/selinux`; `-n` loads nothing.

## Usage

`profiles.yaml` holds the profiles; a pod uses one by setting `seLinuxOptions` in `payload/`.

### Adding a profile

1. Group the AVCs in Loki (`rules` or `paths`; `--since`, `--comm`):

   ```bash
   uv run python .agents/skills/selinux-denials/selinux_denials.py rules --since 7d --comm <command>
   ```
2. Add a `SelinuxProfile` to `profiles.yaml`, merge, and wait until `kubectl get selinuxprofile` shows `Installed`.
3. In a second merge, set `seLinuxOptions.type: <name>.process` at pod level, as Alloy does: per-container levels can break shared volumes.

### Canary

`ansible/playbooks/selinux-canary.yaml` trials enforcing mode on one worker and arms a ten-minute rollback first.

1. Review the denials; every profile must be `Installed`. For ARC, the skill's `arc_canary.py <worker> <image>` renders an offline smoke Job.
2. Run the playbook; it refuses a control plane or a non-permissive worker.

   ```bash
   uv run ansible-playbook -i ansible/inventory.yaml ansible/playbooks/selinux-canary.yaml --limit <worker>
   ```
3. Watch SSH, Cilium, CSI, pods and AVCs. After ten minutes `getenforce` shows the rollback; `sudo setenforce 0` rolls back at once.

### Seccomp

`runtime-default-log` in `seccomp-profiles.yaml` is the runtime's default profile with the log flag: the same refusals, each a `SECCOMP` record in [Loki](<https://homelab.wlkr.ch/platform/logging/index.md>). A pod opts in with `localhostProfile: operator/runtime-default-log.json`, merged after the profile shows `Installed`; Authentik and [Alloy](<https://homelab.wlkr.ch/platform/logging/index.md>) do. `arc-jobs` extends it for buildah, for the runners' [job pods](<https://homelab.wlkr.ch/platform/github-runners/index.md#job-pods>).

- **Only for containers that drop every capability**: the runtime adds syscalls per capability; this copy has none.
- **It goes stale.** After a containerd update, regenerate it with the skill's `gen_seccomp_profile.py` from `.info.runtimeSpec.linux.seccomp` of such a container's `crictl inspect`.
- **A record names no pod**: match `subj`'s category pair with `ps -eZ`.
- **`clone3` is missing from Loki.** The profile refuses it so glibc falls back to `clone`, and [Alloy](<https://homelab.wlkr.ch/platform/logging/index.md>) drops those records; the journal keeps them:

  ```bash
  ssh core@<node> sudo journalctl _AUDIT_TYPE=1326 --since -1h
  ```

## Health check

| Check | Healthy |
| --- | --- |
| `kubectl -n security-profiles-operator get spod spod` | `STATE` is `RUNNING` |
| `kubectl -n security-profiles-operator get ds spod` | One pod per node, control planes included |
| `kubectl get selinuxprofile,seccompprofile` | Every profile `Installed` |

## Pitfalls

- **Two policy files.** `selinuxd` writes `policy.33`, the kernel's version, beside the shipped `policy.35`; a `semodule -B` with the host's tools rewrites only the latter, and the node boots the stale one.
- **The operator rejects ARC's `mounton`, `relabelfrom` and `relabelto`** despite successful dry runs, and `baseline` and `restricted` block custom types for ARC and Rex. Test kube-vip adoption: search cannot remove manifests.
- **Upstream does not test it:** its Flatcar end-to-end job sets `E2E_TEST_SELINUX=false`.
- **A fresh node has no profiles** until its `spod` pod runs; what a node needs to boot belongs in the node template.
- **`keycreate: invalid argument` at sandbox creation**: the node's store lost a profile `selinuxd` records as installed; a new `spod` pod reinstalls them all.
