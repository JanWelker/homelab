---
name: renovate-audit
description: Check Renovate coverage for new or stale version pins, ignored image tags, digests and chart overrides. Use for missed updates, dashboard errors and shared pin branch failures in homelab or homelab-apps.
---

# Renovate coverage

Read `docs/development/maintenance.md#renovate` for the shared policy and
manager scope. Check the affected repository's own `renovate.json`, lockfile
and Dependency Dashboard. Work from its root. Use the locked CLI, not a
floating npm download.

## Extraction

```bash
npm ci --ignore-scripts --prefix .github/tools
```

In `homelab`, run the CI coverage check first:

```bash
uv run --no-project scripts/renovate-coverage.py
```

This compares extracted packages with candidate pins and checks versioning.
It doesn't prove a datasource returns releases. Check additional files or
fields outside its scope, including chart overrides and custom annotations.
For `homelab-apps` follow `README.md#local-checks` and its own manager rules.
The platform `Makefile` deliberately reads chart versions from Applications.

## Lookup

```bash
LOG_LEVEL=debug .github/tools/node_modules/.bin/renovate --platform=local --dry-run=lookup
```

Inspect relevant package records locally, not full debug logs in PRs. For
each pin, match the file and current value to a manager, package, datasource
and versioning scheme. Distinguish missing extraction, `skipReason`, failed
lookup, a version filter, minimum release age and a failing branch update.
A successful process exit alone proves none of these.

- An inline chart `valuesObject` is not a values file. Check the effective
  manager before adding a `# renovate:` annotation or moving a pin.
- Compare bare tags with full references: a bare tag cannot hold a digest,
  and a custom full reference needs a valid replacement template. One bad
  replacement can block the shared `renovate/pin-dependencies` branch.
- Use the official source that builds the artifact. Flatcar's sysext
  releases supply Kubernetes here; containerd is part of Flatcar.
- Render chart defaults at the current and proposed revisions. Drop an
  override only when the new chart supplies the required version or newer.
  Coordinate Prometheus operator CRDs before or with the stack.

Fix tracking separately from the version update. Run the repository's config
validator, repeat the affected extraction or lookup, and report evidence per
pin, including any lookup that couldn't be verified.
