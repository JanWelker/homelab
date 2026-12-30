# OpenBao

[OpenBao](<https://openbao.org/>) is the cluster's secret store, an open-source fork of HashiCorp Vault, [chosen over sealed-secrets and SOPS](<https://homelab.wlkr.ch/architecture/decisions/index.md#openbao-not-sealed-secrets-or-sops>). It holds every secret the cluster consumes, surfaced as native `Secret` objects by the [External Secrets Operator](<https://homelab.wlkr.ch/platform/external-secrets/index.md>).

```
flowchart LR
    Operator([Operator]) -->|bao CLI| Bao[(OpenBao<br/>KV v2)]
    ESO[External Secrets<br/>Operator] -->|read, write once| Store[ClusterSecretStore<br/>openbao / openbao-apps]
    Store -->|Kubernetes auth<br/>kv/namespace/| Bao
    ESO -->|create/update| KSecret[K8s Secret]
    App[App Pod] -->|env / volume| KSecret

    style Bao fill:#e1f5ff,stroke:#0288d1
```

## At a glance

|  |  |
| --- | --- |
| Namespace | `openbao` |
| Depends on | [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) for its Raft volumes. A fresh bootstrap [pauses here](<https://homelab.wlkr.ch/architecture/gitops/index.md#bootstrap-pauses-at-openbao>) until OpenBao is initialised |
| Seal | A [static key](<#seal-key>) every replica unseals itself with after a restart |
| If it is down — or merely sealed | No `ExternalSecret` resolves, so cert-manager cannot renew and pods that mount a materialised Secret will not start |
| Health check | `bao status` on every pod → `Sealed: false`; see [Health check](<#health-check>) |
| UI | `vault.infra.k8s.wlkr.ch` — the one platform UI *not* behind Authentik, deliberately |
| Files | [`payload/platform/openbao/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/openbao>) |

## Configuration

| Property | Value |
| --- | --- |
| Mode | HA, integrated Raft on a Ceph PVC per replica; the replica count is in `application.yaml` |
| Audit storage | Separate PVC on `rook-ceph-block`, written by the `file` audit device — see [Audit devices](<#audit-devices>) |
| TLS | Terminates at the Gateway; plain HTTP at `http://openbao.openbao.svc.cluster.local:8200` |
| Chart | Upstream [`openbao/openbao-helm`](<https://github.com/openbao/openbao-helm>), pinned in `application.yaml` |

| Setting | Why |
| --- | --- |
| Pod security context restated in full | The chart's `securityContext.pod` and `.container` replace rather than merge, so a block that names only what differs loses the rest. The image's `USER` is a name, so without the numeric IDs the kubelet refuses the container as unprovably non-root. The full block lets the namespace enforce `restricted` ([security policies](<https://homelab.wlkr.ch/platform/security-policies/index.md#pod-security-admission>)) |
| `unauthenticated_metrics_access` | `/v1/sys/metrics` otherwise wants a token the ServiceMonitor lacks. |
| `retry_join` stanzas | `bao operator init` initialises one Raft cluster on one pod; these make the other replicas join it. `service_registration "kubernetes"` only labels pods `active` and `standby` |
| `serverTelemetry.grafanaDashboard` | Renders OpenBao's upstream dashboard (grafana.com 23725) |
| `server.gateway.httpRoute` | The chart renders the UI's `HTTPRoute`, to the `active` Service so the browser never lands on a standby; the chart's warning about terminating TLS concerns certificate authentication, which nothing here uses |

### Audit devices

Two, declared as `audit` stanzas in the server config in `application.yaml` (this OpenBao refuses `bao audit enable` over the API): a `file` device on the audit PVC, and a second `file` device on `stdout`, which [Alloy](<https://homelab.wlkr.ch/platform/logging/index.md>) ships to Loki with the rest of the container's output. Without one, who read which secret is recorded nowhere; with only one, a full PVC would make OpenBao refuse every request, because a request no enabled device can log is refused. Values are HMACed in both; paths and identities are not. The config is read at start-up and the StatefulSet updates `OnDelete`, so a change lands at each pod's next restart — see [Rolling out a new revision](<#rolling-out-a-new-revision>).

`OpenBaoSecretReadOutsideEso` in [`loki-rules.yaml`](<https://homelab.wlkr.ch/platform/logging/index.md#alerting>) fires on a `kv/data/` read by anything but the External Secrets Operator's roles: the operator, a root token, or a token that should not exist. A standby audits a request before it resolves the token, so its `please forward to the active node` rejections carry no identity; the rule drops them, and every `ClusterSecretStore` targets `openbao-active`.

```text
{namespace="openbao", container="openbao"} |= `"type":"response"` |= `kv/data/` | json | __error__=""
```

### Seal key

One key opens the storage and every [snapshot](<#backups>). The recovery shares, counted in `scripts/bao-init.sh`, only authorise a [root token](<#generating-a-root-token>).

| Setting | Why |
| --- | --- |
| `seal "static"` in `application.yaml` | A restart needs no operator and no outside service — see [the decision](<https://homelab.wlkr.ch/architecture/decisions/index.md#openbao-not-sealed-secrets-or-sops>) |
| The key in the Secret `openbao-seal` | Whoever reads it, cluster-admin or an etcd copy with its [encryption key](<https://homelab.wlkr.ch/architecture/security/index.md#encryption-at-rest>), already reads every materialised Secret |
| Created by `make bao-init`, never overwritten | ESO reads from OpenBao, a loop; a pod waits in `ContainerCreating` for it |
| `immutable`, `velero.io/exclude-from-backup` | Velero's backup would hold it beside the snapshots it opens |

### KV layout

One KV v2 engine at `kv/`; every leaf is `<workload>/<purpose>`, where a workload's prefix is its namespace, the only one [its store](<#kubernetes-auth>) reaches. ExternalSecrets omit ESO's `data/` prefix. A path is written by exactly one of two things: a `PushSecret` beside the `ExternalSecret` that reads it, when every value is random — see [Generated secrets](<#generated-secrets>) — or `make bao-secrets`, when a value belongs to an account outside the cluster. A path never mixes the two, because a `bao kv put` replaces the whole path.

| Path | Keys | Read by |
| --- | --- | --- |
| `authentik/config` (generated) | `secret-key`, `bootstrap-password`, the ArgoCD and Grafana client id/secret pairs | Authentik, ArgoCD and Grafana — generating the OIDC credentials up front keeps both sides of each integration declarative |
| `cert-manager/route53` | `access-key-id`, `secret-access-key` | The `certificates` Application |
| `external-dns/route53` | `access-key-id`, `secret-access-key` | external-dns |
| `monitoring/grafana-admin` (generated) | `password` | Grafana |
| `cilium/bgp` | `password` | The BGP session's TCP MD5 password, also on the router — [BGP session password](<https://homelab.wlkr.ch/platform/cilium/index.md#bgp-session-password>) |
| `monitoring/smtp` | `username`, `password`, `to` | Alertmanager |
| `kneadtime/config` | `vapid-private-key` | The Knead Time reminder service — a P-256 key in PEM that signs every push; rotating it retires every subscription taken with the old one |
| `claude-homelab/argocd` | `token` | The homelab session's Argo CD API token — [Agent account](<https://homelab.wlkr.ch/platform/argocd/index.md#agent-account>); empty until generated |
| `shot-bridge/accounts` | `lm-username`, `lm-password`, `apns-key-id`, `apns-key-p8` | The Shot Timer bridge's La Marzocco login and APNs key — [Shot Timer bridge](<https://homelab-apps.wlkr.ch/shot-bridge/#secrets>); the APNs keys are empty until the key is created |
| `arc-runners/github-app` | `app-id`, `installation-id`, `private-key` | The GitHub App the Actions runners register with — [GitHub runners](<https://homelab.wlkr.ch/platform/github-runners/index.md#github-app>); empty until the app is created |
| `claude-<session>/github` | `token` | One agent session's GitHub PAT, for any session name: `make claude-session-pat SESSION=<session>` stores it, adding `DELETE=1` removes the path. Not part of `make bao-secrets`; write it before the session's first sync. Empty until typed in |
| `backup/nas-etcd`, `backup/nas-openbao`, `backup/nas-velero` | `access-key-id`, `secret-access-key` | [NAS buckets](<https://homelab.wlkr.ch/operations/backups/index.md#nas-buckets>) |
| `velero/repository` (generated) | `password` | Velero, as the kopia password of every backup repository — [Repository password](<https://homelab.wlkr.ch/platform/velero/index.md#repository-password>); changing it orphans every volume backup |
| `<app>/oidc` | Only the client ID or secret shared with Authentik | Publish before granting read access in `scripts/lib/bao-platform.hcl` |
| `dependency-track/sbom-upload` | `api-key` | The SBOM upload job, [Dependency-Track](<https://homelab-apps.wlkr.ch/dependency-track/#secrets>); written even when empty, so the job fails on its own rather than stalling the sync |

The `route53` leaves use separate IAM users: cert-manager's [policy](<https://homelab.wlkr.ch/platform/cert-manager/index.md#configuration>) allows only `_acme-challenge` TXT records, while a stolen external-dns key can repoint hostnames.

### Generated secrets

Every random value — session keys, break-glass admin passwords, OIDC client pairs — comes from an ESO `Password` generator, written into OpenBao by a `PushSecret` in the same file as the `ExternalSecret` that reads it back: `payload/platform/authentik/secrets.yaml` here, `<app>/secrets.yaml` in the workloads repository. A fresh cluster needs no prompt for them, and a workload that adds a path needs no change to this repository.

| Setting | Why |
| --- | --- |
| `updatePolicy: IfNotExists` | ESO checks each property before writing it and skips one that exists, so a value is written once and the next reconcile's freshly generated one is discarded |
| `deletionPolicy: None` | Deleting the `PushSecret`, or its Application, leaves the value in OpenBao; the policy grants no `delete` either |
| `symbols: 0`, `allowRepeat: true` | Alphanumeric only, so a value survives a URL, a `.env` line and a shell unquoted; repeats allowed because without them the generator cannot produce more than ten digits |
| `encoding` or a `template` where the reader wants a format | Umami's keys are hex, Dependency-Track's KEK is base64 of 32 bytes |
| One `Password` per path, its `secretKeys` the property names | A generator produces one map per call; one key per property keeps every value independent |
| Sync wave `-2` in the workloads repository | Its `ExternalSecret`s sit at `-1`, and ArgoCD waits for a wave to be healthy before the next |

ESO refuses to write into a path it did not create (`secret not managed by external-secrets`), which keeps it away from everything `make bao-secrets` wrote. Reading a generated value, such as the `akadmin` password, after [Authenticating locally](<#authenticating-locally>):

```bash
bao kv get -mount=kv -field=bootstrap-password authentik/config
```

### Operator credential

No root token outlives the command that needs it. `make bao-init` ends by creating a userpass login for the scripts and revoking the root token; the password lands in `output/credentials/openbao-operator.json` (mode `0600`). The policy and login are written by `bao_create_operator` in `scripts/lib/bao.sh`, which also strips `root_token` from the key file. No target writes a `.bak`; one beside it is a stale hand copy, so delete it.

| Setting | Why |
| --- | --- |
| The `operator` policy: `kv/` read, write and delete, `sys/storage/raft/snapshot` read | Everything `make bao-secrets`, `make claude-session-pat`, [rotation](<#rotating-a-credential>) and a [snapshot](<#backups>) need; policies, auth methods and snapshot restores still need root |
| `sys/generate-root-token/*` and `sys/decode-token` in the same policy | Since OpenBao 2.6 `bao operator generate-root` needs a token, so without these a revoked root could not be regenerated; the recovery shares still decide |
| `token_ttl` and `token_max_ttl`, short | The scripts cache the token in the pod; one a dropped connection leaves behind expires on its own, and the exit trap revokes it sooner |
| Userpass, not OIDC | Authentik reads its own database password from OpenBao, so an Authentik login would be a loop |
| The scripts fall back to the root token in `openbao-init.json` | A cluster initialised before this keeps working, with a warning, until `make bao-rotate-root` creates the login and revokes the root token |

### Kubernetes auth

ESO authenticates with a short-lived ServiceAccount JWT, which OpenBao validates against the TokenReview API (`rbac.yaml` binds `system:auth-delegator` to the `openbao` ServiceAccount) and answers with a token bound to one policy. Two `ClusterSecretStore`s in `cluster-secret-store.yaml` log in with their own roles, so what a namespace can reach follows from the store it is allowed to use:

| Store | Who may use it | Logs in as | Reaches |
| --- | --- | --- | --- |
| `openbao` | Platform namespaces | `external-secrets-vault` in `external-secrets` | Platform prefixes and named OIDC paths only; writes to `authentik/`, `monitoring/` and `velero/` |
| `openbao-apps` | The workload and agent-session namespaces the store lists | `external-secrets-vault` in the `ExternalSecret`'s own namespace | `kv/<namespace>/`, with create, read and update |

| Setting | Why |
| --- | --- |
| `openbao-apps` names no ServiceAccount namespace | ESO then requests the token in the namespace of the `ExternalSecret` or `PushSecret`, and the `external-secrets-apps` policy templates that namespace, as OpenBao read it from the token, into its paths. One role serves every workload |
| Both stores list their namespaces by name, and `bao-policies.sh` binds the `external-secrets-apps` role to the `openbao-apps` list | A label would not do: a workload may ship its own `Namespace` with any label. A role bound to every namespace would let any new `external-secrets-vault` ServiceAccount log in. A platform namespace that reads a secret adds itself to `openbao`, a workload to `openbao-apps` ([steps](<https://homelab.wlkr.ch/platform/external-secrets/index.md#adding-a-secret>)) |
| An agent session is a `claude-<session>` namespace, declared in `pod-security.yaml` and listed on `openbao-apps` | Its token at `kv/claude-<session>/github` sits in the one prefix its namespace reaches. `namespace-name-guard` keeps `apps` from creating it, so a session is a platform change, then `make bao-policies`, then the workloads repository |
| Each workload ships an `external-secrets-vault` ServiceAccount | The role is bound to that name; `automountServiceAccountToken: false`, because only ESO needs a token for it |
| Referent stores report `Valid` without logging in | ESO cannot know the namespace until an `ExternalSecret` names the store, so a missing role or ServiceAccount shows on the `ExternalSecret`, not the store |

One more role, `openbao-snapshot`, belongs to no store: it is bound to the `openbao-snapshot` ServiceAccount in `backup` and reads the Raft snapshot and nothing else, for the nightly [snapshot CronJob](<https://homelab.wlkr.ch/operations/backups/index.md#openbao>).

`cluster-secret-store.yaml` also owns the platform ServiceAccount. `make bao-init` installs the roles and policies on a fresh cluster. After changing `scripts/bao-policies.sh`, the platform ACL or the `openbao-apps` list, run `make bao-policies`. It verifies the stored platform ACL against Git, then revokes the [generated root token](<#generating-a-root-token>). Check the publishing `PushSecret` and Authentik's `ExternalSecret` refreshed successfully.

## Usage

### Bootstrap

1. Create the seal key, initialise and configure the engine and ESO's auth. Safe to re-run: each configuration step is skipped if already in place, and an initialised cluster is left alone.

   ```bash
   make bao-init
   ```

   > **Move the seal key before you do anything else**
   >
   > `make bao-init` writes the [seal key](<#seal-key>) to `output/credentials/openbao-seal.key`, the recovery shares to `openbao-init.json` and the [operator login](<#operator-credential>) to `openbao-operator.json` (mode `0600`, gitignored). Copy all three into a password manager off this cluster, then delete the first two. Without the seal key the data and every snapshot are lost: no share replaces it.
2. Write the values that belong to outside accounts — the prompts follow [Quickstart step 11](<https://homelab.wlkr.ch/quickstart/index.md>). The generated paths need nothing: their `PushSecret`s write them once the store validates.

   ```bash
   make bao-secrets
   ```
3. Confirm the stores validate:

   ```bash
   kubectl get clustersecretstore
   ```

### Authenticating locally

```bash
kubectl -n openbao port-forward svc/openbao-active 8200:8200 &   # a standby rejects requests
export BAO_ADDR=http://127.0.0.1:8200
bao login -method=userpass username=operator   # password from openbao-operator.json
```

### Storing and reading a secret

```bash
bao kv put kv/cert-manager/route53 access-key-id='AKIA...' secret-access-key='...'
printf '%s' '{"access-key-id":"AKIA...","secret-access-key":"..."}' \
  | bao kv put -mount=kv cert-manager/route53 -     # what make bao-secrets does: JSON on stdin
bao kv get kv/cert-manager/route53
```

### Rotating a credential

A typed value is rotated with `make bao-secrets`, which asks per existing path whether to overwrite it; a generated one by deleting its path, after which the `PushSecret` writes a whole new set within its `refreshInterval`.

1. Rotate the path. For a typed value, answer `y` for that path; the others are left alone. `FORCE=1 make bao-secrets` overwrites every ordinary path without asking; `kneadtime/config` still wants a typed `OVERWRITE`, and without a terminal every existing path is left alone.

   ```bash
   make bao-secrets
   ```

   For a generated path, delete it, [authenticated locally](<#authenticating-locally>). Every key in it changes, with the consequences the reading component's page lists — for `authentik/config` that is every session, token and platform OIDC client at once:

   ```bash
   bao kv metadata delete -mount=kv <path>
   ```
2. Push the new value into the `Secret` now rather than at the next `refreshInterval`: [force a sync](<https://homelab.wlkr.ch/platform/external-secrets/index.md#usage>) of each `ExternalSecret` that reads it.
3. Restart whatever read the old value into an environment variable; a rotated `Secret` reaches a running pod only through a rollout.

## Health check

```bash
for pod in $(kubectl -n openbao get pods -l app.kubernetes.io/name=openbao -o name); do
  kubectl -n openbao exec "$pod" -- bao status
done
kubectl get clustersecretstore
kubectl get externalsecret -A
```

`bao status` should show `Initialized: true`, `Sealed: false`, and `HA Mode: active` on one pod with `standby` on the others; it exits `0` unsealed, `2` sealed and `1` unreachable. Every `ClusterSecretStore` should report `Ready=True`.

`prometheusrule.yaml` mails `OpenBaoSealed` per pod sealed past the rule's `for`, read from the `openbao-sealed` pod label, as a sealed pod reports Ready, and `OpenBaoNoActiveNode` when no unsealed active pod is scraped. Both [hold Kured](<https://homelab.wlkr.ch/platform/kured/index.md#configuration>).

## Pitfalls

> [!WARNING]
>
> **Ready does not mean unsealed**
>
> The readiness and liveness probes answer healthy while sealed (`sealedcode=204`), so the StatefulSet still creates the next pod; only `bao status` and `OpenBaoSealed` tell you OpenBao is usable. While sealed no `ExternalSecret` resolves, so cert-manager loses its Route53 credentials and nothing breaks until a certificate expires up to sixty days later.

> [!WARNING]
>
> **A `PushSecret` cannot add a key to a path `make bao-secrets` wrote**
>
> A path written before its `PushSecret` existed carries no `managed-by` metadata, so a new key on it fails with `secret not managed by external-secrets` and the `PushSecret` goes Degraded. The existing keys are unaffected. Mark the path as ESO's once, and the next reconcile adds the key: `bao kv metadata put -mount=kv -custom-metadata=managed-by=external-secrets <path>`.

> [!WARNING]
>
> **`#` and `!` on a command line**
>
> Inside double quotes an interactive bash expands `!` from history before the quotes are considered, and an unquoted `#` truncates the line. Both are silent and store a credential that does not work. Use single quotes, or write the secret as JSON and pass `@file` — a missing file then fails loudly.

## Recovery

### A sealed replica

A replica unseals itself on start; deleting the pod retries.

| Symptom | Fix |
| --- | --- |
| `ContainerCreating`, `secret "openbao-seal" not found` | Put the saved key in `output/credentials/openbao-seal.key` and run `make bao-init`, which recreates only the Secret |
| Log `failed to decrypt keys from storage`: the Secret holds another key, as after a foreign snapshot | Delete the Secret, then as above, then each pod |
| Log `seal migration`: the storage predates the seal key | `make bao-seal-migrate`: before the stanza merges, to create the Secret, and after the sync, with the Shamir shares in `openbao-init.json`. Then store the key and take a new snapshot |
| `Vault is not initialized`: it never joined Raft | Point it at the leader once, below |

```bash
kubectl -n openbao exec openbao-1 -- \
  bao operator raft join http://openbao-0.openbao-internal:8200
```

### Rolling out a new revision

`OnDelete` leaves a chart or config change's new `updateRevision` unapplied, and `KubeStatefulSetUpdateNotRolledOut` fires, until every pod restarts. Standbys first, the active replica last, so leadership moves once:

1. For a version bump, take a [snapshot](<https://homelab.wlkr.ch/operations/backups/index.md#openbao>) first; downgrading does not undo a data-store change.
2. Find the active replica and confirm all three are unsealed.

   ```bash
   for p in openbao-0 openbao-1 openbao-2; do echo "$p: $(kubectl -n openbao exec $p -c openbao -- bao status | grep -E '^(Sealed|HA Mode)' | tr -s ' ' | paste -sd ' ' -)"; done
   ```
3. Each standby in turn: delete the pod, wait for Ready, and check it rejoined unsealed as a standby.

   ```bash
   kubectl -n openbao delete pod openbao-0 && kubectl -n openbao wait --for=condition=Ready pod/openbao-0 --timeout=5m
   ```
4. The active replica last, the same way; a standby takes over.
5. Confirm the rollout.

   ```bash
   kubectl -n openbao get sts openbao -o jsonpath='{.status.currentRevision} {.status.updateRevision}{"\n"}'
   ```

### Generating a root token

For what the operator policy does not cover — a policy, an auth method, a snapshot restore, or the operator login itself broken. Needs the operator login and a threshold of recovery shares; each step runs in the pod.

1. Log in as the operator; it prompts for the password from `openbao-operator.json`.

   ```bash
   kubectl -n openbao exec -it openbao-0 -- bao login -method=userpass username=operator
   ```
2. Generate a one-time password and start the attempt with it; note both the OTP and the nonce.

   ```bash
   kubectl -n openbao exec openbao-0 -- bao operator generate-root -generate-otp
   kubectl -n openbao exec openbao-0 -- bao operator generate-root -init -otp=<otp>
   ```
3. Enter one share per run until the threshold is met; the last prints `Encoded Token`.

   ```bash
   kubectl -n openbao exec -it openbao-0 -- bao operator generate-root -nonce=<nonce>
   ```
4. Decode it into the root token.

   ```bash
   kubectl -n openbao exec openbao-0 -- bao operator generate-root -decode=<encoded-token> -otp=<otp>
   ```
5. Do the one job with it, then revoke it and clear the pod's token cache.

   ```bash
   kubectl -n openbao exec -i openbao-0 -- bao login -     # paste the root token, then Ctrl-D
   kubectl -n openbao exec openbao-0 -- bao token revoke -self
   kubectl -n openbao exec openbao-0 -- sh -c 'rm -f "$HOME/.bao-token"'
   ```

With the operator login gone too, no token can start an attempt: set `disable_unauthed_generate_root_endpoints = false` in the listener stanza in `application.yaml`, restart the pods, and drive the deprecated `sys/generate-root/*` API with the shares; revert the setting afterwards.

To recreate the operator login with that root token, put it as `root_token` into a copy of `openbao-init.json`, move `openbao-operator.json` aside, and run `make bao-rotate-root`, which writes a new password and revokes the token.

### Backups

A CronJob saves a Raft snapshot nightly; it, the snapshot by hand and the restore are in [Backups & Recovery](<https://homelab.wlkr.ch/operations/backups/index.md#openbao>); a snapshot opens only with the [seal key](<#seal-key>).
