# Flatcar homelab

Bare-metal Kubernetes on Flatcar Container Linux. Ansible and a PXE boot server
bring the nodes up; ArgoCD owns everything after that.

Work from the repository root. For an operational task, read the matching
`.agents/skills/<name>/SKILL.md` and its linked runbook. The skills are
ordinary Markdown; no plugin, MCP server or personal skill library is required.
Use the configured read-only context for diagnosis. If access is missing,
report the check the operator needs to run. Never switch to admin, read
`output/credentials/` or include secret values in output.

## Deployment model

`payload/` is the cluster and ArgoCD syncs all of it; nothing is applied by
hand after bootstrap. Read `docs/architecture/gitops.md` before touching
`payload/`. The rules there that cost the most when skipped:

- Nothing orders the Applications and every `application.yaml` carries the
  same `syncPolicy` with `retry`; copy it from a sibling, except `kube-vip`
  ([Sync policy](docs/architecture/gitops.md#sync-policy)).
- A fresh cluster looks stuck at OpenBao until the `make bao-*` targets run
  ([Bootstrap convergence](docs/architecture/gitops.md#bootstrap-convergence)).
- Moving a resource between Applications takes two merges, and deleting an
  Application by hand means stripping its finalizer first
  ([Moving a resource](docs/architecture/gitops.md#moving-a-resource-to-another-application)).
  Removing a workload takes three, the cascade first, or deleting its
  directory orphans everything
  ([Removing an application](https://homelab-apps.wlkr.ch/conventions/#removing-an-application)).
- Renovate moves version pins. Don't bump them by hand or repeat them in
  prose. The `Makefile` reads chart versions from the owning `application.yaml`
  ([Version pins](docs/architecture/gitops.md#version-pins)).
- Long explanations belong in `docs/`, not in YAML comments. Changes land
  through PRs off `main`.

## Reading the docs

Read `docs/` first. For workload changes, use the `homelab-apps` checkout
(`HOMELAB_APPS`, default `../homelab-apps`) and its `AGENTS.md`. Without
a checkout, start at <https://homelab-apps.wlkr.ch/llms.txt> and fetch the
relevant pages. Each site also publishes `/llms-full.txt`.

## Writing docs

`docs/` is reference material, not an essay collection. It grows with a new
component and with nothing else: an edit to an existing page leaves it the
same length or shorter (`wc -w docs/*.md docs/*/*.md`, dated logs excluded).

- **Say each fact once, site-wide.** The sync policy, bootstrap convergence
  and version pins live in `docs/architecture/gitops.md`; the rollout order and the
  2.5x-peak memory rule in `docs/platform/index.md`; the OpenBao unseal
  consequences in `docs/platform/openbao.md`; the inventory variables in the
  Quickstart; the Renovate policy in `docs/development/maintenance.md`.
  Everywhere else is one clause and a link.
- **One sentence of why per rule.** No history, postmortems, or "this page
  previously claimed". If the reasoning needs a paragraph it goes in
  `docs/architecture/decisions.md`.
- **Never restate values from `payload/` or `ansible/`.** Link the file and
  explain why the setting is what it is. Numbers rot on the next Renovate merge.
- **Tables and numbered steps over prose.** A runbook is numbered steps with one
  code block each. Headings are nouns a reader would search for, not essay
  titles.
- **Platform pages share one skeleton:** intro, At a glance, Configuration,
  Usage, Health check, Pitfalls, and Recovery only where a real runbook exists.
- **Dated logs are their own page**, like `docs/operations/triage-2026-09-20.md`.
  The reference page keeps the method and links the log.
- Register new pages in `zensical.toml` under `nav` and `plugins.llmstxt.sections`
  (globs count). Search both repositories for `#anchor` before renaming a heading.
- **A gap found is a gap closed now.** Whenever a question is answered from
  the manifests, the Ansible inventory, a chart's values or the live cluster
  because the docs did not have it, write it into the page where a reader
  would look for it, in the same PR. The docs are the reference; a fact that
  only lives in a config file is the next lookup.

## Bootstrap

`make bootstrap` installs only what ArgoCD needs to run; the steps, what each
one waits for and where `output/credentials/` comes from are in
`docs/quickstart.md`. `make clean` deletes the credentials and they cannot be
regenerated identically.

## Checks before pushing

Run the applicable [checks](docs/development/contributing.md#checks) after
`uv sync`. For docs, include `uv run scripts/docs-length.py origin/main`.
For `payload/`, render before testing conventions; the server dry run needs
a disposable `kind-*` context. For pins, check
[Renovate coverage](docs/development/maintenance.md#manager-rules).
Report any check you couldn't run.
