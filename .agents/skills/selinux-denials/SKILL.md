---
name: selinux-denials
description: Interpret SELinux AVCs or seccomp refusal logs on Flatcar, choose a narrow workload fix and verify a Security Profiles Operator profile. Use for canary preparation before enforcement; node-rollout covers the fleet.
---

# SELinux denials

Start at `docs/platform/security-profiles-operator.md` and confirm the
affected nodes' mode. Compare a representative window including startup
and steady state. A quiet interval does not prove the workload is ready.

## Group the evidence

From the platform root, with authorised access to Loki via the Kubernetes
service proxy:

```bash
uv run python .agents/skills/selinux-denials/selinux_denials.py rules --since 7d
uv run python .agents/skills/selinux-denials/selinux_denials.py rules --since 7d --comm tetragon
uv run python .agents/skills/selinux-denials/selinux_denials.py paths --since 24h --comm ceph-exporter
```

Without proxy access, use Grafana Explore with
`{job="systemd-journal"} |= "avc:" |= "denied"` and the `node` label.

- Counts are log lines, not accesses. Permissive mode can log once per AVC
  cache entry; `dontaudit` and collection filters also affect coverage.
  Check collection and the time window before interpreting a gap.
- `comm` is a thread name. Map it to the workload using node, timestamp,
  source type and category pair. Compare `scontext` with `tcontext`:
  different MCS categories can explain a denial despite a type allow rule.
- Separate necessary access from harmless probes. Don't load generated
  rules for `container_t`; they grant access to every process of that type.

## Choose the narrowest fix

1. Check ownership, mounts and host-path labels. Keep host changes in the
   node template and workload security contexts in their owning manifests.
   Check namespace admission constraints before proposing a custom type.
   Don't escalate a workload to unconfined just to remove an AVC.
2. Where a workload needs its own `SelinuxProfile`, review the operator's
   denied types and permissions. Inherit the `container` template and grant
   only the verified type, class and permission combinations. Recording
   requires an audit log these nodes do not have.
3. Merge the profile in `payload/platform/security-profiles-operator/` first.
   Wait for Installed on every affected node. In a second merge set
   `seLinuxOptions.type: <name>.process` at pod level; per-container category
   differences can break access to shared volumes.
4. The operator owns the writable policy store. Don't reload it with host
   tools. For a Flatcar base policy change see `#templates` and adjacent
   `gen_base_template.py`. For seccomp see `#seccomp` and
   `gen_seccomp_profile.py`; the logging copy still refuses calls and only
   fits containers that drop all capabilities.

## Verify before enforcing

For ARC, render a single-use Job for an isolated Flatcar test cluster from
the platform root. Supply the pinned Buildah image from the consuming
repository's `image.yaml` and a worker present in the test inventory:

```bash
uv run python .agents/skills/selinux-denials/arc_canary.py "$worker" "$image"
```

Review before use. Keep the ARC namespace admission, seccomp profile and
runtime identical. The Job uses the runner template without credentials or
a push. It exercises COPY and RUN from scratch. Do not sync a TTL Job as a
permanent Argo resource: pruning would trigger another build. Verify the
worker's enforcing mode independently before and after the run, and match
the logged process context to the AVCs. A successful smoke build still
needs the real no-push workflow to cover runner setup and file staging.

### ARC review fixtures

Keep `arc-guard.yaml` and `arc-domain.yaml` outside `payload/` during review.
The worker trial in [#1696](https://github.com/JanWelker/homelab/issues/1696)
reached only user-namespace creation. The sysctl read followed that failure.
Do not grant mounts or relabelling from permissive logs alone.

1. Isolate trusted builds from the shared `homelab-runner` identity and its
   pod exec rights. Verify workflow authorization before granting a custom type.
   A workflow selecting a runner label alone is insufficient authorization.
2. Keep baseline admission. It currently rejects custom types even for the
   proposed identity. Resolve this before activation; the guard only denies.
3. In isolation, test the guard first: reject shared creators, other
   namespaces, container overrides, image changes and ephemeral injection.
   Check ordinary pods and metadata-only updates still work.
4. Only after those checks, stage the profile separately, verify Installed,
   then repeat the bounded test. Keep the operator denylist intact.

Compare the same workload and paths after sync, including a startup. With
operator approval use the bounded one-worker canary in
`docs/platform/security-profiles-operator.md#usage`. Watch SSH, Cilium, CSI,
pod readiness and AVCs; confirm rollback with `getenforce` before proceeding.
Stop on any regression. A permanent change follows `node-rollout`.

Report the grouped evidence, chosen fix, rollout state, remaining denials
and any untested path.
