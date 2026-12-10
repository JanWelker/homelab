# Authentik

[Authentik](<https://goauthentik.io/>) is the cluster's identity provider. Every platform UI sits behind one login instead of a chart-default password each — and Hubble UI, which ships no authentication at all, would otherwise publish every network flow in the cluster to anyone who could reach the hostname.

| Service | Authentication |
| --- | --- |
| ArgoCD | OIDC, local admin **disabled** |
| Grafana | OIDC, login form disabled |
| Umami | Proxy outpost **in front of** its own login; the tracker paths pass through — see [Pitfalls](<#pitfalls>) |
| Rook dashboard, Hubble UI, Prometheus, Alertmanager, Flowscape, Extractor admin UI | Proxy outpost |
| Wollbi-Fescht, Wollbi Adventsfenster | OIDC for the Payload editors, bound to `wollbi-editors` rather than `infra-users`, see [Groups and roles](<#groups-and-roles>) |

## At a glance

|  |  |
| --- | --- |
| Namespace | `authentik` |
| Depends on | [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md>) for its OIDC client secrets, [CloudNativePG](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md>) for the database, [Rook-Ceph](<https://homelab.wlkr.ch/platform/rook-ceph/index.md>) under it |
| If it is down | Every platform UI loses its only login — see [When Authentik is down](<#when-authentik-is-down>) |
| Health check | `kubectl -n authentik get pods,clusters` → server and worker Ready, `authentik-db` healthy |
| UI | `auth.k8s.wlkr.ch` |
| Files | [`payload/platform/authentik/`](<https://github.com/JanWelker/homelab/tree/main/payload/platform/authentik>) |

## Configuration

### Integration styles

**OIDC**, for applications that can do it themselves: ArgoCD and Grafana map group membership to a role. **Proxy**, for the rest: the hostname resolves to Authentik's embedded outpost, a reverse proxy that authenticates the request and only then forwards it to the backend. It needs nothing from the application and protects exactly as far as nothing else can reach the backend.

```
flowchart LR
    U([Browser]) --> GW[infra-gateway / apps-gateway]
    GW -->|argo, monitoring, OIDC workloads| APP[ArgoCD / Grafana / OIDC workloads]
    APP -.->|OIDC redirect to auth.k8s.wlkr.ch| AK[Authentik]
    GW -->|hubble, rook, prometheus, alertmanager, home, flowscape, analytics, extractor-admin| AK
    AK -->|authenticated| BE[Hubble UI / Ceph dashboard / ...]
```

### One hostname

Authentik answers on `auth.k8s.wlkr.ch` only, on `apps-gateway`, which the LAN reaches through the router's local record and the outside through Route53. Every OIDC client and the embedded outpost use that one name.

The outpost sends the browser to its `authentik_host` to authenticate, so that name must resolve wherever a proxied application is reached from. `blueprints.yaml` pins `authentik_host` because the embedded outpost otherwise fills it from `web.base_url` on first start and never updates it.

> [!WARNING]
>
> **A client must never mix names**
>
> The `iss` claim is the hostname the token was issued through. A discovery URI on one name and a redirect on another fails every login with an error that blames the token. Should a second hostname ever come back, pin each client to exactly one.

### Where the proxied routes point

A proxied application's route lives with the application: Hubble's in `payload/platform/cilium/`, Rook's in `payload/platform/rook-ceph/`, Prometheus's and Alertmanager's in `payload/platform/monitoring/`, and Home Assistant's, Flowscape's, Umami's and the Extractor admin UI's in the [workloads repository](<https://homelab.wlkr.ch/development/add-workload/index.md>), each with `authentik-server` as `backendRef`. Gateway API forbids a cross-namespace `backendRef` unless the target namespace grants it, so `referencegrant.yaml` here allows `HTTPRoute` objects from exactly those namespaces to that Service only. A proxied workload is therefore two pull requests, by design: a workload cannot take itself out from behind the authentication layer on its own.

### Database

`database.yaml` is a CloudNativePG `Cluster` with replicas, backed up as in [Backups](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#backups>). Every login on every platform UI goes through Authentik, so its database must survive a node drain: with one instance a reboot kills the database; with replicas, the operator's PodDisruptionBudgets hold the drain until it has switched the primary over, a few seconds without a writer. The chart's own Postgres subchart is off — both rules are in [the contract](<https://homelab.wlkr.ch/platform/cloudnative-pg/index.md#the-contract>).

The replicas only survive a node loss while they sit on separate nodes, which the operator's own `preferred` anti-affinity does not guarantee — hence the `topologySpreadConstraints` block, under the rule in [Replica placement](<https://homelab.wlkr.ch/platform/index.md#replica-placement>).

### Chart values

| Setting | Why |
| --- | --- |
| `authentik.disable_update_check`, `authentik.disable_startup_analytics` and `authentik.avatars` | Telemetry is switched off in config, not permitted by network policy — the same rule as Grafana, Loki and Alloy. `avatars` only seeds a fresh database: since 2024.2 the setting lives in **System → Settings**, and an existing install keeps calling Gravatar until it is set to `initials` there. Blueprints cannot set it: system settings are an internally managed model, and upstream declined a config-level override in [goauthentik/authentik\#26470](<https://github.com/goauthentik/authentik/issues/26470>) |
| `authentik.web.base_url` | Authentik builds e-mail links and outpost redirects from it and cannot infer it; unset, every admin page shows "The base URL has not been configured". |
| `metrics.enabled` and `metrics.serviceMonitor.enabled` | The ServiceMonitor renders only when both are set; the switch alone produces nothing, silently. The worker is scraped too: tasks, outpost state and blueprint runs are measured there |
| `postgresql.enabled: false`, `authentik.postgresql.host: authentik-db-rw` and the `global.env` entry | The database is the `Cluster` above. The password is the one CloudNativePG generated into `authentik-db-app`, read as `AUTHENTIK_POSTGRESQL__PASSWORD` from that Secret; it is never copied into OpenBao or Git |
| `server.serviceAccountName` and `automountServiceAccountToken` | The chart applies the switch only with a name set; see [Default ServiceAccount tokens](<https://homelab.wlkr.ch/platform/security-policies/index.md#default-serviceaccount-tokens>) |
| `server.topologySpreadConstraints` | The chart's `podAntiAffinity` preset is `soft`, which is not enough to hold the replicas apart — see [Replica placement](<https://homelab.wlkr.ch/platform/index.md#replica-placement>). The worker is not replicated and needs none |
| `worker.podAnnotations` `homelab.wlkr.ch/secret-generation` | Bumped whenever `authentik-secrets` or a workload's `authentik-secrets-<workload>` gains a key, so ArgoCD restarts the worker in the same sync — see [Pitfalls](<#pitfalls>) |
| `worker.volumes` `blueprints-workloads` | Authentik keys a blueprint instance by file path and name; `blueprints.configMaps` would mount the file under a second path and register it twice. The mount path stays `workloads` for that reason |

### Where a blueprint lives

Providers and applications are blueprints, so a rebuild reproduces them. `!Find` resolves objects Authentik ships, `!KeyOf` references another entry in the same blueprint, and `!Env` reads an environment variable, which keeps client secrets out of Git. `blueprints_discovery` runs on worker startup, hourly and on a file watcher, asynchronously, so anything configuring itself against a provider must tolerate it not existing yet.

| What | Lives in | Why there |
| --- | --- | --- |
| Platform providers, applications, the outpost | `blueprints.yaml` | Mounted into the worker as a ConfigMap |
| A workload's provider and application | `blueprints-workloads.yaml`, one key per workload | A blueprint has full access to Authentik, so it is reviewed as platform code; the [`authentik-foreign-objects`](<https://homelab.wlkr.ch/platform/security-policies/index.md#admission-policies>) policy refuses every Application but `authentik` and `security` here |
| Client credentials | Generated by a `PushSecret` beside their reader — `secrets.yaml` for the platform's, the workload's own `secrets.yaml` for a workload's — and read here by `secrets-<workload>.yaml` | A workload can mint a pair but not register it: the `ExternalSecret` and mount entry here keep SSO onboarding a deliberate two-repository act |
| `secret-generation` | `application.yaml` | A new credential needs the worker restarted |
| The outpost's `providers:` list | `blueprints.yaml` | It replaces one global object; two repositories writing it would overwrite each other |
| `referencegrant.yaml` | Here | A proxied workload's route needs granting from this side |

### One issuer for OpenCloud

OpenCloud's web, desktop, iOS and Android clients are four OIDC clients with IDs fixed by the clients, so four providers in Authentik, each under an application of its own. The server and the native clients verify every token against one issuer, and Authentik derives a provider's issuer from its application slug, so the four would disagree. All four therefore use `issuer_mode: global`, whose issuer is the bare hostname, and the `HTTPRoute` rewrites `/.well-known/openid-configuration` on that hostname to the `opencloud` application's discovery document, which is where OpenCloud and its clients fetch it. The document names the global issuer and the shared endpoints, so it serves the other three providers as well. Nothing else uses the root path: every other provider is found under its slug.

### User settings flow

Dependency-Track keys its accounts on the `preferred_username` claim, so a user who could rename themselves could take over another's account. The `05-user-settings.yaml` blueprint in `blueprints.yaml` therefore gives the default brand its own user settings flow with no username field; a username changes only under **Directory → Users**. It replaces the brand's flow instead of editing the default one because the default blueprint rewrites its own objects on every upgrade, and because the **System → Settings** switch `default_user_change_username` is not a model a blueprint can set.

The e-mail address is fixed the same way. The workloads repository's [Vaultwarden](<https://homelab-apps.wlkr.ch/vaultwarden/#oidc>) is sent `email_verified: true` for every user and attaches an invitation to whoever first logs in with the invited address, so a user who could set their own address could collect someone else's invitation. The flow's policy therefore refuses any change to the address, whatever `default_user_change_email` and the `goauthentik.io/user/can-change-email` attribute say; an address changes only under **Directory → Users**. No API offers a user another way.

### Authentication flow

`auth.k8s.wlkr.ch` is reachable from the Internet, and the default authentication flow lets a user without a device in on a password alone. The `06-authentication.yaml` blueprint gives the default brand its own flow out of the default password and login stages, with three additions. It is an own flow for the same reason as the [user settings flow](<#user-settings-flow>): the default blueprint rewrites its own objects on every upgrade.

| Addition | Why |
| --- | --- |
| Authenticator validation with `not_configured_action: configure`; TOTP and WebAuthn as setup stages, static tokens accepted as a device class | A password alone is one leak away from every application, so a user without a device enrols one at the next login instead of being let through. Static tokens are the recovery codes for a lost phone, enrolled afterwards under **Settings → MFA devices**, which is why they are not offered as the first device |
| A deny stage after identification, selected by a reputation policy on the address and the username | Every failed login lowers both scores, so an address or a username below the policy's `threshold` is refused until Authentik's reputation expiry clears it; the password stage's own five-attempt cancel only ends the current attempt. The policy *passes* for a bad score, so it selects a deny stage rather than guarding the flow, and it is evaluated when the stage is reached because the flow's own policies see an anonymous request before the username is known |
| A passkey on the sign-in form: an own identification stage hiding whether the account exists and a WebAuthn validation stage requiring user verification, and a policy on the password and second-factor bindings that skips both after a passkey login | The device and its PIN or biometric are two factors already, so a passkey alone signs in; the username, password and second factor still work beside it. The browser offers only discoverable credentials, so a security key enrolled as a second factor may need enrolling again under **Settings → MFA devices** before it appears. Safari and Firefox do not autofill into the form's shadow DOM, so the identification stage's passwordless flow, `homelab-passkey`, offers the same validation stage behind a link as a modal prompt; it has no reputation stage, because a signature cannot be guessed |

To lift a lockout early, delete the score under **Customization → Policies → Reputation scores**.

### Branding

The sign-in pages show the homelab logo on isometric containers in its colours. `scripts/authentik-branding.py` renders both as SVG into `branding.yaml`, a ConfigMap the server mounts at `/web/dist/custom`, so Authentik serves them itself under `/static/dist/custom/` and the default brand in `06-authentication.yaml` points at those paths.

| Choice | Why |
| --- | --- |
| A ConfigMap, not an upload under **Brands** | An upload lives in Authentik's media storage, outside Git and outside a rebuild |
| SVG for both | The background scales to any viewport; the logo is the PNG from `docs/assets/images/` in a 160 px wide SVG, which fixes its size on the card and keeps it sharp on high-density screens |
| Navy shading at the top and bottom edges of the background | The language picker and "Powered by authentik" are white and sit there; the picker is in a shadow DOM that brand CSS does not reliably reach |

To change either, edit the script, run `uv run python scripts/authentik-branding.py` and commit the regenerated `branding.yaml`. A mounted ConfigMap updates in the running pods within a minute or two, without a restart.

### Bootstrap credentials

Authentik's built-in bootstrap blueprint creates `akadmin` from `AUTHENTIK_BOOTSTRAP_PASSWORD` only while no `akadmin` exists, and reads nothing from it afterwards. `06-authentication.yaml` then sets the account `is_active: false`: a password-only superuser that never logs in is the one worth guessing, and a disabled one authenticates nowhere. The blueprint touches only `is_active`, so the password and the `authentik Admins` membership stay for break-glass.

Break-glass is `ak shell` from a cluster-admin kubeconfig, which nothing in Authentik can lock out:

```bash
kubectl -n authentik exec deploy/authentik-server -c server -- ak shell -c \
  'from authentik.core.models import User; User.objects.filter(username="akadmin").update(is_active=True)'
```

Then log in with `bootstrap-password` from OpenBao — see [Generated secrets](<https://homelab.wlkr.ch/platform/openbao/index.md#generated-secrets>) — enrol a second factor like any user, and switch the account off again with the same command and `is_active=False`: a blueprint is re-applied only when its file changes, so nothing switches it off for you.

| Variable | Set | Why |
| --- | --- | --- |
| `AUTHENTIK_BOOTSTRAP_PASSWORD` | Always, from `bootstrap-password` | Without it a fresh install creates `akadmin` with no usable password, and the initial-setup flow that sets one is open to whoever reaches `auth.k8s.wlkr.ch` first. Blanking it after the first start buys nothing: the account keeps the password |
| `AUTHENTIK_BOOTSTRAP_TOKEN` | Never | It mints a non-expiring superuser API token, `authentik-bootstrap-token`, which nothing here uses, and while the variable is set the blueprint recreates the token whenever it is deleted |

A cluster installed before the token was dropped still holds it: delete `authentik-bootstrap-token` under **Directory → Tokens and App passwords**, once the worker has restarted without the variable.

### Groups and roles

Authorisation is group membership. The blueprints create these groups; membership is set by hand under **Directory → Groups**:

| Group | Grants |
| --- | --- |
| `infra-users` | Past the Authentik login of every infra application: ArgoCD, Grafana, Hubble, the Ceph dashboard, Prometheus, Alertmanager, Flowscape, Umami and the Extractor admin UI. Grafana `Viewer` for a direct member |
| `argocd-admins` | ArgoCD `role:admin`, and `infra-users` |
| `argocd-viewers` | ArgoCD `role:readonly`, and `infra-users` |
| `grafana-admins` | Grafana `Admin`, and `infra-users` |
| `grafana-editors` | Grafana `Editor`, and `infra-users` |
| `wollbi-editors` | A Payload editor on advent.wollbi.ch and fest.wollbi.ch, created on first sign-in; declared in the two sites' blueprints |

Every infra application carries a policy binding to `infra-users`, so an account outside it, such as a wollbi editor's, is refused by Authentik before the application sees it. The four role groups have `infra-users` as their parent, and Authentik counts a child group's members as members of the parent. Grafana only sees the groups a user belongs to directly, and with `role_attribute_strict` it refuses a login that matches none of its three. ArgoCD's `policy.default` is empty, so a user in neither ArgoCD group gets **no** access. The wollbi sites bind `wollbi-editors` instead.

## Usage

### Client secrets

The OIDC client IDs and secrets are generated once into OpenBao and read by both sides — Authentik through `!Env`, ArgoCD and Grafana through their own `ExternalSecret` — so a rebuilt Authentik gets the same credentials and nothing is copied out of a UI. The `PushSecret` in `secrets.yaml` writes `kv/authentik/config` once — see [Generated secrets](<https://homelab.wlkr.ch/platform/openbao/index.md#generated-secrets>) — with the secret key, the bootstrap password and the ArgoCD and Grafana client pairs; its `Password` generator's `secretKeys` is the list of keys. A workload's client credentials go in the workload's own path, read by its own `secrets-<workload>.yaml` mounted `optional`: rewriting `kv/authentik/config` would rotate the secret key that signs every session and token, and External Secrets fails an `ExternalSecret` whole when one key is missing, so a shared one would leave a cluster without the workload with no `AUTHENTIK_SECRET_KEY` either.

The first administrator is created through `akadmin`, switched on for the occasion as in [Bootstrap credentials](<#bootstrap-credentials>); the steps are in [Quickstart step 12](<https://homelab.wlkr.ch/quickstart/index.md#setup>).

### Adding an application

1. Generate its client credentials into OpenBao with a `PushSecret` beside the workload's own `ExternalSecret`, and read them here with an `ExternalSecret` mounted `optional`, like `secrets-dependency-track.yaml`. A public client (PKCE, as OpenCloud's) has no credentials; its fixed client IDs sit in the blueprint, so skip this step and step 3.
2. Add the provider and application as a key of `blueprints-workloads.yaml`: an OAuth2 provider with `grant_types`, or a proxy provider added to the outpost's `providers:` list in `blueprints.yaml`.
3. Hand the worker the credentials: a `secretRef` to `authentik-secrets-<workload>` with `optional: true` under `global.envFrom`. Bump `homelab.wlkr.ch/secret-generation` in a later PR, once that Secret exists: bumped together, the worker starts without it.
4. For a proxied application, point its `HTTPRoute` at `authentik-server`, add its namespace to `referencegrant.yaml`, and add a `toEndpoints` rule for its pods to the `authentik-server` policy in `payload/platform/security/network-policies/authentik.yaml`: the outpost dials the backend, and without the rule the login succeeds and the request after it times out.
5. Bind `infra-users` to an infra application in the blueprint, as an `authentik_policies.policybinding` with the application as `target`. An application with no binding is open to every Authentik account.

### Adding a user

1. Create the account under **Directory → Users**.
2. Add it to `infra-users`, or to a role group from [Groups and roles](<#groups-and-roles>), under **Directory → Groups**. Membership is not blueprinted because that would put a username in the repository, and only a superuser passes the bindings without it.

## Health check

When every login fails, in this order:

1. Server and worker are Ready and the database is healthy:

   ```bash
   kubectl -n authentik get pods,clusters
   ```
2. The discovery document names the one hostname as `issuer`:

   ```bash
   curl -s https://auth.k8s.wlkr.ch/application/o/argocd/.well-known/openid-configuration | jq .issuer
   ```
3. The embedded outpost is healthy (`Outposts` in the admin UI, or):

   ```bash
   kubectl -n authentik logs deploy/authentik-server | grep -i outpost | tail
   ```
4. The worker applied the blueprints — a failed one names its file:

   ```bash
   kubectl -n authentik logs deploy/authentik-worker | grep -i blueprint | tail
   ```

## Pitfalls

> [!CAUTION]
>
> **A new client credential needs the worker restarted**
>
> `envFrom` injects `authentik-secrets` **once, when the pod starts**. A blueprint reading a newly added credential through `!Env` on a running worker gets an empty string and creates a provider that answers 404 on its discovery endpoint. Bumping `secret-generation` restarts the worker in the sync that adds the credential; `kubectl rollout restart` fixes a running cluster but leaves nothing for the next one.

> [!CAUTION]
>
> **A blueprint is code with admin rights**
>
> The worker applies a blueprint with full access to Authentik's models, so one can create a superuser or add someone to `argocd-admins`. That is why every blueprint lives here and the workloads repository cannot write into `authentik`.

> [!WARNING]
>
> **OAuth2 providers must name their grant types**
>
> `grant_types` defaults to an empty list. A provider that omits it serves no grants, and every login fails with `invalid_request: The request is otherwise malformed`.

> [!WARNING]
>
> **The outpost entry replaces its provider list**
>
> `authentik_outposts.outpost` sets `providers` wholesale. Every proxied application must be listed there; adding one and forgetting the list silently unassigns the others, which fail open.

> [!NOTE]
>
> **Umami is the exception**
>
> It has a login of its own and upstream ships no OIDC provider to replace it, so the outpost sits *in front of* it: browser users authenticate twice. Umami's tracker script and collect endpoint are loaded by every visitor of every site that embeds it, so `skip_path_regex` lets `/script.js` and `/api/send` through; the rest of the dashboard and API stays behind the login.

## Recovery

### When Authentik is down

Single sign-on is a single point of failure for logging in at all. Every step needs a working `kubectl`, so keep a kubeconfig off-cluster; selfHeal reverts a `kubectl patch`, so each switch is a pull request, which ArgoCD syncs without a login. Revert them once Authentik is back.

1. ArgoCD: merge `admin.enabled: "true"` in `payload/argocd/values.yaml`, restart the server, which generates `argocd-initial-admin-secret`, and read the password as in [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>).

   ```bash
   kubectl -n argocd rollout restart deploy/argocd-server
   ```
2. Grafana: the admin account works through the API as it is. For the UI, merge `auth.disable_login_form: false` under `grafana.ini` in `payload/platform/monitoring/application.yaml` and log in as `admin` at `/login?disableAutoLogin=true` with the password from OpenBao, see [Resetting the Grafana admin password](<https://homelab.wlkr.ch/platform/monitoring/index.md#resetting-the-grafana-admin-password>).

   ```bash
   kubectl -n openbao exec openbao-0 -- bao kv get -mount=kv -field=password monitoring/grafana-admin
   ```
3. Proxied dashboards have no bypass; port-forward instead.

   ```bash
   kubectl -n kube-system port-forward svc/hubble-ui 8080:80
   ```

### ArgoCD's API key account

Disabling the local admin also removes its `apiKey` capability. If a token is needed, add an account scoped to what the token is for rather than re-enabling admin:

The `claude` account is one, for the in-cluster agents; see [Agent account](<https://homelab.wlkr.ch/platform/argocd/index.md#agent-account>). The shape:

```yaml
configs:
  cm:
    accounts.mcp: apiKey
  rbac:
    policy.csv: |
      p, role:mcp, applications, get, */*, allow
      g, mcp, role:mcp
```
