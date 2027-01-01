# Triage 2026-12-04

Every critical and high finding on a running image, from `kubectl get vulnerabilityreports` and the [Dependency-Track](<https://homelab-apps.wlkr.ch/dependency-track/>) portfolio, read by the method in [Vulnerability Triage](<https://homelab.wlkr.ch/operations/vulnerabilities/index.md>). Candidate images were scanned locally with the same Trivy database before any disposition named a fixed release. Earlier dispositions that did not change are in [Triage 2026-11-21](<https://homelab.wlkr.ch/operations/triage-2026-11-21/index.md>).

## Actions

| Image | Finding | Disposition |
| --- | --- | --- |
| `security-profiles-operator/selinuxd-el9` | Three criticals and over a hundred highs, nearly all fixable: RHEL 9.2 base, Go 1.19 | **Resolved: the override is back on quay.io's image**, now `security-profiles-operator/selinuxd-el10` in [`application.yaml`](<https://github.com/JanWelker/homelab/blob/main/payload/platform/security-profiles-operator/application.yaml>). The image was from June 2023 and runs privileged on every node. `containers/selinuxd` builds images on every push but published none, and the chart still pinned the 2023 digest, so no update could reach the pin ([containers/selinuxd\#167](<https://github.com/containers/selinuxd/issues/167>), [security-profiles-operator\#3757](<https://github.com/kubernetes-sigs/security-profiles-operator/issues/3757>)). A weekly build of upstream's own Dockerfile, [selinuxd-image](<https://github.com/JanWelker/selinuxd-image>), bridged the gap until upstream published again on 2026-12-07 |
| `library/python:3.14-slim` in `sbom-upload` (homelab-apps) | `certifi`, CVE-2026-144304 | **Unblocked** (renovate-config\#21). Docker Hub lists ten pages of tags, so Renovate found no timestamp for the digest and held the update; the platform jobs' digest was bumped by hand on 2026-11-21 and is clean. Not reachable either way: it is pip's bundled copy and no job runs pip |

## Scanner artifacts

| Image | Finding | Disposition |
| --- | --- | --- |
| Eleven Alpine images (hubble-ui, kured, Dependency-Track, k8s-sidecar, OpenBao, OpenCloud, Tetragon, Trivy, Trivy Operator, Umami) | `zlib`, ALPINE-CVE-2026-4738, critical in Dependency-Track only | **Scanner artifact.** The advisory is GDAL's copy of zlib's `contrib/infback9`; Alpine's `libz` exports no `inflateBack9`. Suppressed in Dependency-Track (homelab-apps\#495) |
| `coredns/coredns` | Eleven highs against `github.com/coredns/coredns` | **Scanner artifact.** The module version is a pseudo-version that sorts below every fixed release |
| `library/python`, `k8s-sidecar`, `knead-time-push`, `ceph/ceph` | `setuptools`, `msgpack`, `urllib3` | **Not reachable.** pip's bundled packages or an unused `setuptools`; nothing installs packages at runtime |

## Waiting on release

| Image | Finding | Disposition |
| --- | --- | --- |
| `cephcsi` v3.18.1 | `ca-certificates` critical, two hundred Rocky 10 highs | **Waiting on release.** v3.18.2 carries the same packages; the 3.18 canary has none of the criticals. The tag comes from the Rook chart's CSI image set |
| `csi-resizer`, `csi-provisioner`, `csi-snapshotter` | `grpc` | **Waiting on release.** The current sidecar releases scan clean; Rook's next chart brings them |
| `velero` v1.18.2 | `grpc`, `go-jose`, `openssl` | **Waiting on release.** v1.19.0 scans clean; the chart still ships 1.18.2 |
| `metrics-server`, `hubble-ui` | Go modules, Alpine `openssl` | **Waiting on release.** Newer images have fewer findings; no chart ships them yet |
| `home-assistant` 2026.12.0 | `ffmpeg` critical, `python-jose` critical | **Not reachable, waiting on release.** No camera or stream integration is configured. Alpine has the fixed `ffmpeg`; `python-jose` has no fix |
| `goauthentik/server` 2026.8.7 | `libxml2`, `openssl` | **No fix in Debian 13** for `libxml2`, and Authentik parses SAML with it, so it is not a scanner artifact. `openssl` waits on Authentik 2026.11.0, pending in Renovate |
| `cloudnative-pg/postgresql`, `plugin-barman-cloud-sidecar` | `libxml2`, gnupg, perl, ncurses, Python | **No fix in Debian.** The `minimal` flavour ships the same packages at the same versions, so it does not change the critical and high count |
| `umami` 3.5.1 | `tar`, `undici` in the global pnpm, `effect` | **Not reachable** for pnpm's packages: at start pnpm only runs scripts |
| `rook/ceph` | Go standard library in `s5cmd` | **Unchanged** since 2026-11-21 |
| Kubernetes control plane, etcd, kube-state-metrics, OpenBao, cert-manager, Trivy, Grafana, Alloy, descheduler, `agent-mooring` | `grpc`, `go-jose`, Go standard library | **Routine Go churn**, see the [filing policy](<https://homelab.wlkr.ch/operations/vulnerabilities/index.md#filing-policy>) |
