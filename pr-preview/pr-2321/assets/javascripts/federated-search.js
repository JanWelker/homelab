/*
 * Federated search: one search box over this site and its sibling.
 *
 * The theme loads search.json once and resolves every result against this
 * site's base URL. This script answers that one request with both indexes
 * merged, and points a sibling result back at the sibling site the moment
 * it is hovered, focused or followed. It has to run before the theme's
 * bundle, so overrides/main.html loads it from <head>, and it is the same
 * file in homelab and homelab-apps.
 */
(() => {
  const { url, name } = document.currentScript.dataset;
  if (!url) return;

  const sibling = new URL(url);
  // A path segment no page has. It survives the theme's own URL resolution
  // and marks the results that belong to the sibling.
  const marker = "__sibling__/";
  // Past this the search opens with this site's own pages only.
  const timeout = 4000;

  const isIndex = (target) => {
    const { origin, pathname } = new URL(target, location.href);
    return origin === location.origin && pathname.endsWith("/search.json");
  };

  const load = async (target, options) => {
    const response = await fetch(target, options);
    if (!response.ok) throw new Error(`${target}: ${response.status}`);
    return response.json();
  };

  const merge = async (target) => {
    const [own, other] = await Promise.all([
      load(target),
      load(new URL("search.json", sibling), {
        signal: AbortSignal.timeout(timeout),
      }).catch(() => null),
    ]);
    for (const item of other?.items ?? []) {
      own.items.push({
        ...item,
        location: marker + item.location,
        path: [name, ...(item.path ?? [])],
      });
    }
    return new Blob([JSON.stringify(own)], { type: "application/json" });
  };

  // The theme fetches the index with XMLHttpRequest and reads status and
  // response on load. Any failure here falls through to the real request.
  const { open, send } = XMLHttpRequest.prototype;
  const indexes = new WeakMap();

  XMLHttpRequest.prototype.open = function (method, target, ...rest) {
    if (isIndex(target)) indexes.set(this, `${target}`);
    else indexes.delete(this);
    return open.call(this, method, target, ...rest);
  };

  XMLHttpRequest.prototype.send = function (...args) {
    const target = indexes.get(this);
    if (!target) return send.apply(this, args);
    merge(target).then(
      (response) => {
        Object.defineProperties(this, {
          status: { value: 200 },
          response: { value: response },
        });
        this.dispatchEvent(new ProgressEvent("load"));
      },
      () => send.apply(this, args),
    );
  };

  // A result is a link inside the search dialog's shadow root, and following
  // it goes through a second, temporary link. Both pass through here first.
  const redirect = (event) => {
    for (const element of event.composedPath()) {
      if (!(element instanceof HTMLAnchorElement)) continue;
      const at = element.href.indexOf(marker);
      if (at !== -1) {
        element.href = sibling.href + element.href.slice(at + marker.length);
      }
      return;
    }
  };

  for (const type of ["pointermove", "pointerdown", "focusin", "click", "auxclick"]) {
    window.addEventListener(type, redirect, true);
  }
})();
