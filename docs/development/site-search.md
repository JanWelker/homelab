---
description: "How the search box on this site also returns pages of the applications site, and what to check after a theme upgrade."
---

# Site Search

The search box covers this site and the
[applications site](https://homelab-apps.wlkr.ch/): each loads the other's
search index in the browser and lists its pages among the results. Nothing is
shared at build time, so neither repository waits on the other.

## At a glance

| Piece | File | Role |
| --- | --- | --- |
| Script | [`docs/assets/javascripts/federated-search.js`](https://github.com/JanWelker/homelab/blob/main/docs/assets/javascripts/federated-search.js) | Merges the two indexes and sends a sibling result to the sibling site |
| Template | [`overrides/main.html`](https://github.com/JanWelker/homelab/blob/main/overrides/main.html) | Loads the script from `<head>`: it has to run before the theme's bundle, and `extra_javascript` loads after it |
| Setting | `[project.extra.federated_search]` in [`zensical.toml`](https://github.com/JanWelker/homelab/blob/main/zensical.toml) | Names the sibling |

The script is the same file in both repositories; a change goes to both.

## Configuration

| Key | Meaning |
| --- | --- |
| `url` | Base URL of the sibling site, with the trailing slash. Its `search.json` is fetched from there |
| `name` | Label that leads the breadcrumb of every sibling result, so a reader sees which site a hit is on |

Delete the table to switch it off: the template then loads no script and the
search covers this site alone.

The sibling must allow cross-origin reads of `search.json`. GitHub Pages sends
`Access-Control-Allow-Origin: *` on every file; another host needs the header
set.

## Behaviour

1. The theme requests its own `search.json`. The script answers that request
    with both indexes merged.
2. A sibling entry is stored under the path `__sibling__/`, because the theme
    resolves every result against this site's base URL.
3. Hovering, focusing or following such a result rewrites its link to the
    sibling site. The search term travels along, so the page opens with the
    matches highlighted.

The sibling's index is read on each page load, so a page published there is
searchable here at once.

## Health check

Search for `vaultwarden`, which only the applications site documents. The
results carry the breadcrumb `Applications docs`, and the first one opens on
`homelab-apps.wlkr.ch` with the term highlighted.

## Pitfalls

| Symptom | Cause |
| --- | --- |
| Only this site's pages are found | The sibling did not answer within four seconds, or without the CORS header. The search falls back to this site's index and logs nothing |
| A result opens a 404 under `/__sibling__/` | The theme changed how it follows a result, so the link was not rewritten |
| No sibling results after a Zensical upgrade | The script depends on three theme internals: the index is fetched with `XMLHttpRequest`, it is one `search.json` holding `items` with a `location` each, and locations are resolved against the base URL. Run the health check on the pull request preview of every `zensical` bump |
