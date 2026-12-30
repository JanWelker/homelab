# Contributing

A merge to `main` is a deployment: ArgoCD applies `payload/` to real hardware, and there is no staging cluster in between. The checks below exist to make that routine.

## Setup

```bash
uv sync                     # virtualenv and dependencies, including dev tools
uv run pre-commit install   # the same linters CI runs
```

## Checks

```bash
uv run pre-commit run --all-files       # the fast offline checks below, plus gitleaks
```

Individual checks:

```bash
uv run yamllint --strict -f github .
uv run zensical build --clean --strict        # docs site
npm ci --ignore-scripts --prefix .github/tools
.github/tools/node_modules/.bin/markdownlint-cli2 '**/*.md'
uv run ruff check . && uv run ruff format --check .   # python only
uv run scripts/render-charts.py --out output/rendered   # payload only
uv run pytest -q                              # python, payload conventions
(cd ansible && uv run ansible-lint)           # ansible only
uv run scripts/server-dry-run.py --check-contracts output/rendered  # payload, kind
make ignition-check                           # ansible only, not in pre-commit
shellcheck -x --severity=warning scripts/*.sh scripts/lib/*.sh   # shell only
actionlint && uvx zizmor .github/workflows   # workflows only
uv run scripts/docs-length.py origin/main   # docs only: no page grows
```

Admission conformance installs prerequisites and fixtures in disposable `kind-*`.

`--strict` is what CI uses. A page not registered in `nav` in `zensical.toml` fails the build, deliberately. On a pull request, the `argo-diff-preview` workflow comments the rendered manifest diff; read it, since a three-line values change can render as two hundred lines of different objects. All workflows: [Maintenance](<https://homelab.wlkr.ch/development/maintenance/index.md#ci-workflows>).

## Make targets

Every target in the `Makefile`, and the page that explains it. The ones that touch the cluster read `output/kubeconfig` (`KUBECONFIG=<file>` picks another).

| Target | Does | Page |
| --- | --- | --- |
| `setup` | Creates the virtualenv with every tool | [Setup](<#setup>) |
| `download` | Fetches and verifies the Flatcar image, syslinux and the sysexts | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>) |
| `config` | Renders the Ignition configs, PXE menus and credentials from the inventory | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>), [Ansible](<https://homelab.wlkr.ch/architecture/ansible/index.md#playbooks>) |
| `ignition-check` | Validates every host's rendered Ignition and kubeadm configs | [Checks](<#checks>) |
| `artifacts` | `download` then `config` | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>) |
| `serve` | Runs the TFTP and HTTP boot server | [Boot server](<https://homelab.wlkr.ch/architecture/boot-process/index.md#boot-server>) |
| `reinstall` | Arms a node (`LIMIT=<node>`) or, after a typed confirmation, every node to wipe and install on its next network boot | [Node Lifecycle](<https://homelab.wlkr.ch/operations/nodes/index.md#rebuilding-or-repartitioning-a-node>) |
| `reinstall-cancel` | Disarms them again | [Switching back to local boot](<https://homelab.wlkr.ch/architecture/boot-process/index.md#switching-back-to-local-boot>) |
| `kubeconfig` | Copies the admin kubeconfig to `output/kubeconfig` | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>) |
| `check-context` | Guard the cluster targets depend on: fails without a kubeconfig |  |
| `bootstrap` | `install-cilium`, `install-argo`, `bootstrap-apps` in one go | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>) |
| `install-cilium` | Gateway API CRDs and Cilium, at the pinned versions | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>) |
| `install-argo` | The argo-cd chart, at the pinned version | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>) |
| `bootstrap-apps` | The AppProjects and the `argocd` Application; ArgoCD owns everything after | [Quickstart](<https://homelab.wlkr.ch/quickstart/index.md#setup>) |
| `storage-check` | Walks the Rook chain and binds a test PVC | [Is storage ready?](<https://homelab.wlkr.ch/platform/rook-ceph/index.md#is-storage-ready>) |
| `bao-init` | Initialises, unseals and configures OpenBao once | [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#bootstrap>) |
| `bao-unseal` | Unseals every sealed replica from the key file (`KEYFILE=<file>` picks another) | [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#unsealing-after-a-restart>) |
| `bao-policies` | Rewrites ESO's policies and Kubernetes auth roles | [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#kubernetes-auth>) |
| `bao-secrets` | Prompts for the typed secrets and writes them | [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#bootstrap>) |
| `bao-rotate-root` | Replaces a kept root token with the operator login | [OpenBao](<https://homelab.wlkr.ch/platform/openbao/index.md#operator-credential>) |
| `claude-session-pat` | Stores (`SESSION=<name>`) or removes (`DELETE=1`) one agent session's GitHub token | [Claude agents](<https://homelab-apps.wlkr.ch/claude-agents/>) |
| `untaint`, `taint` | Removes and restores the control-plane taint | [Single-node clusters](<https://homelab.wlkr.ch/quickstart/index.md#single-node-clusters>) |
| `fonts[-check]`, `mermaid[-check]` | Downloads the pinned webfonts or Mermaid, or diffs them against what is committed | [Vendored assets](<#vendored-assets>) |
| `clean-artifacts`, `clean` | Deletes the generated files, or everything under `output/` after asking | [Repository layout](<https://homelab.wlkr.ch/architecture/index.md#repository-layout>) |

## Branches and commits

Branch names are prefixed by area: `docs/`, `feat/`, `fix/`, `chore/`. Commit messages follow [Conventional Commits](<https://www.conventionalcommits.org/>):

```text
docs: explain the stack choices and collect the known limitations
fix(bootstrap): repoint the install targets at the files that exist
chore(deps): update helm release kube-prometheus-stack to v89
```

The body explains *why*; the diff already says what.

> [!WARNING]
>
> **Do not hand-edit version numbers**
>
> `targetRevision` in the manifests and the versions in `ansible/inventory.yaml` are owned by Renovate — see [Maintenance](<https://homelab.wlkr.ch/development/maintenance/index.md#renovate>). A hand bump conflicts with, or is reverted by, the next Renovate PR. The bootstrap targets in the `Makefile` read the same `targetRevision` values rather than pinning their own — see [Version pins](<https://homelab.wlkr.ch/architecture/gitops/index.md#version-pins>).

## Review

`.github/CODEOWNERS` assigns every path to the repository owner, which requests that review; it is not required, because an author cannot approve their own pull request. `main` requires every CI job by name; which Renovate PRs merge on them alone is in [Automerge policy](<https://homelab.wlkr.ch/development/maintenance/index.md#automerge-policy>).

`AGENTS.md` holds repository instructions. Edit runbooks and helpers in `.agents/skills/`; `.claude/skills` is a compatibility link.

## Documentation

The site is built with [Zensical](<https://zensical.org/>) from `docs/`, configured in `zensical.toml`, and published to GitHub Pages by `.github/workflows/docs.yaml` at [https://homelab.wlkr.ch/](<https://homelab.wlkr.ch/>). It is deliberately not hosted on the cluster, so it stays readable when the cluster is not. The build also writes `llms.txt`, `llms-full.txt` and a `.md` twin of every page for LLM clients ([llmstxt.org](<https://llmstxt.org/>)); the sections of `llms.txt` are listed in `zensical.toml` under `plugins.llmstxt`, so a new section in `nav` needs an entry there too.

| Stage | What happens |
| --- | --- |
| Build | `docs.yaml` runs `zensical build --clean --strict` on push to `main` |
| Deploy | The workflow drops a `.nojekyll` marker into `site/` (otherwise Pages runs Jekyll, which drops paths it considers private) and pushes `gh-pages` without force, sparing `pr-preview/` |
| Previews | `preview.yaml` publishes every pull request under `pr-preview/`; closing it removes the preview. Its path filter must match `docs.yaml`, because this is the only `--strict` build a PR gets |

Locally:

```bash
uv run zensical serve   # http://localhost:8000, rebuilds on save
uv run zensical build   # one-off build into site/ (gitignored)
```

### Conventions

- Every page is registered in `nav`; cross-references are relative Markdown paths (`platform/openbao.md`, `../quickstart.md`) so they resolve on the site and on GitHub.
- Diagrams use Mermaid fences; the runtime is a [vendored asset](<#vendored-assets>).
- Markdown is linted by `lint-markdown.yaml` and the `markdownlint-cli2` pre-commit hook. `MD046`: a blank line followed by an indented line reads as a code block, so keep `!!!` admonition bodies to a single paragraph. `MD007`: nested lists indent by four spaces.
- Inline HTML is limited to `<div>` (`MD033` in `.markdownlint-cli2.yaml`), which the card grids on hub pages need.
- Theme templates are overridden by a same-named file under `overrides/` (`theme.custom_dir`): `partials/source.html` drops the repository-facts call that 404s without releases, and `main.html` loads the [site search](<https://homelab.wlkr.ch/development/site-search/index.md>) script.

### Vendored assets

The site serves fonts and Mermaid itself, making no third-party requests:

| Asset | Served from | Pinned in |
| --- | --- | --- |
| [Inter](<https://github.com/rsms/inter/releases>), [JetBrains Mono](<https://github.com/JetBrains/JetBrainsMono/releases>) | `docs/assets/fonts/`, declared by `docs/stylesheets/fonts.css` (`theme.font = false`) | `scripts/update-fonts.sh` |
| [Mermaid](<https://www.npmjs.com/package/mermaid>) | `docs/assets/javascripts/`, loaded by `extra_javascript`, which stops the theme fetching it from unpkg.com | `scripts/update-mermaid.sh` |

Licences sit next to the files; Renovate tracks the pins.

> [!WARNING]
>
> **A vendored-asset PR needs a second commit**
>
> Renovate moves the pin but cannot write the files. Check out the branch, run `make fonts` or `make mermaid`, and commit the result. `fonts-check.yaml` runs the matching `-check` target, which fails the branch until that commit arrives and so holds the automerge. Mermaid stays on the theme's major.
