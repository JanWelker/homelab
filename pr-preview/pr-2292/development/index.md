# Development

How to change this repository without surprising the cluster. Manifests live under `payload/` and are applied by ArgoCD; documentation lives under `docs/`; workloads live in [`homelab-apps`](<https://github.com/JanWelker/homelab-apps>).

- **[Contributing](<https://homelab.wlkr.ch/development/contributing/index.md>)**

  ---

  Repository setup, the checks to run, commit conventions, and the documentation build.
- **[Adding a Workload](<https://homelab.wlkr.ch/development/add-workload/index.md>)**

  ---

  A new application, from the ArgoCD Application to the documentation page the build fails without.
- **[Adding a Platform Component](<https://homelab.wlkr.ch/development/add-platform-component/index.md>)**

  ---

  A new directory under `payload/platform/`, and everything a component needs before its first sync: the Application, the policies, the pin and the page.
- **[Maintenance](<https://homelab.wlkr.ch/development/maintenance/index.md>)**

  ---

  The CI workflows, and what Renovate may and may not merge on its own.
- **[Site Search](<https://homelab.wlkr.ch/development/site-search/index.md>)**

  ---

  One search across both sites.
