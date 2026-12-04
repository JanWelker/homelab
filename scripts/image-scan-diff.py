#!/usr/bin/env python3
"""Fail a pull request that introduces a fixable critical vulnerability, or an
image the nodes cannot pull.

Renders every ArgoCD Application under two checkouts, collects the container
images each one references, and scans with Trivy only the images the pull
request changes. A changed image fails the check when it carries a fixable
CRITICAL that the image it replaces did not: an existing finding that is
waiting on a release is not a reason to block the bump that gets closer to
it, and a new one is exactly when a person should look. Before scanning, a
changed image must resolve in its registry to a manifest for the nodes'
platform: an index without one fails the pull on every node.

    image-scan-diff.py <base-checkout> <head-checkout> [<glob> ...]

The globs select application manifests relative to each checkout and default
to the platform layout. Requires helm and trivy on PATH.
"""

import fnmatch
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request

import yaml

IMAGE_RE = re.compile(r"""^\s*(?:image|imageName):\s*["']?([^\s"'#]+)""", re.MULTILINE)
KUSTOMIZATIONS = ('kustomization.yaml', 'kustomization.yml', 'Kustomization')
DEFAULT_GLOBS = ('payload/platform/*/application.yaml', 'payload/argocd/application.yaml')
NODE_PLATFORM = 'linux/amd64'
MANIFEST_TYPES = ', '.join(
    (
        'application/vnd.oci.image.index.v1+json',
        'application/vnd.docker.distribution.manifest.list.v2+json',
        'application/vnd.oci.image.manifest.v1+json',
        'application/vnd.docker.distribution.manifest.v2+json',
    )
)


def sources(spec):
    """The Application's source list, whether it is single- or multi-source."""
    return spec.get('sources') or [spec['source']]


def excluded(name, pattern):
    """Whether an ArgoCD directory.exclude glob matches a file name.

    ArgoCD uses Go's glob syntax, which fnmatch covers except for the brace
    group `{a,b}` -- expanded here into one fnmatch per alternative.
    """
    group = re.search(r'\{([^}]*)\}', pattern)
    if not group:
        return fnmatch.fnmatch(name, pattern)
    return any(
        excluded(name, pattern[: group.start()] + alt + pattern[group.end() :])
        for alt in group.group(1).split(',')
    )


def render_chart(source, values_refs):
    """helm template for one chart source; returns the manifests as text."""
    helm = source.get('helm', {})
    args = [
        'helm',
        'template',
        'scan',
        source['chart'],
        '--repo',
        source['repoURL'],
        '--version',
        str(source['targetRevision']),
        '--include-crds',
    ]
    with tempfile.TemporaryDirectory() as workdir:
        for values_ref in helm.get('valueFiles', []):
            values_file = values_ref
            for ref, ref_root in values_refs.items():
                values_file = values_file.replace(f'${ref}/', f'{ref_root}/')
            args += ['--values', values_file]
        if 'valuesObject' in helm:
            path = pathlib.Path(workdir, 'values.yaml')
            path.write_text(yaml.safe_dump(helm['valuesObject']), encoding='utf-8')
            args += ['--values', str(path)]
        # From an empty directory: helm prefers a local directory over the
        # repository when both carry the chart's name. That directory is not
        # the checkout, so every $values path has to be absolute.
        result = subprocess.run(args, cwd=workdir, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        print(
            f'::warning title={source["chart"]}::helm template failed: '
            f'{result.stderr.strip()[-400:]}'
        )
        return ''
    return result.stdout


def kustomize_charts(directory):
    """The `helmCharts` of a kustomization in directory, as Application chart sources."""
    path = next((directory / n for n in KUSTOMIZATIONS if (directory / n).is_file()), None)
    if not path:
        return []
    charts = (yaml.safe_load(path.read_text(encoding='utf-8')) or {}).get('helmCharts') or []
    return [
        {
            'repoURL': chart['repo'],
            'chart': chart['name'],
            'targetRevision': chart['version'],
            'helm': {'valuesObject': chart.get('valuesInline') or {}},
        }
        for chart in charts
    ]


def images_of(root, app_path):
    """Every image reference an Application deploys, from charts, a kustomization's
    `helmCharts` and files."""
    spec = yaml.safe_load(app_path.read_text(encoding='utf-8'))['spec']
    text = []
    refs = {s['ref']: str(root.resolve()) for s in sources(spec) if 'ref' in s}
    for source in sources(spec):
        if 'chart' in source:
            text.append(render_chart(source, refs))
        elif 'path' in source:
            directory = root / source['path']
            text += [render_chart(chart, refs) for chart in kustomize_charts(directory)]
            exclude = source.get('directory', {}).get('exclude', '')
            for file in sorted(directory.glob('*.yaml')):
                if not excluded(file.name, exclude):
                    text.append(file.read_text(encoding='utf-8'))
    return set(IMAGE_RE.findall('\n'.join(text)))


def all_images(root, globs):
    """Every image referenced by the Applications the globs select under root."""
    found = set()
    for pattern in globs:
        for app in sorted(root.glob(pattern)):
            found |= images_of(root, app)
    return {i for i in found if '/' in i or ':' in i}


def repository(image):
    """The image reference without its tag and digest."""
    name = image.split('@', 1)[0]
    return name.rsplit(':', 1)[0] if ':' in name.split('/')[-1] else name


def reference(image):
    """(registry host, repository, tag or digest), with Docker Hub's defaults."""
    name, _, digest = image.partition('@')
    tag = ''
    if ':' in name.split('/')[-1]:
        name, tag = name.rsplit(':', 1)
    first, _, rest = name.partition('/')
    if rest and ('.' in first or ':' in first or first == 'localhost'):
        registry, repo = first, rest
    else:
        registry, repo = 'registry-1.docker.io', name if '/' in name else f'library/{name}'
    if registry == 'docker.io':
        registry = 'registry-1.docker.io'
    return registry, repo, digest or tag or 'latest'


def bearer_token(challenge, repo, opener):
    """Anonymous pull token for a `WWW-Authenticate: Bearer ...` challenge."""
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    query = {'service': params.get('service', ''), 'scope': f'repository:{repo}:pull'}
    url = params['realm'] + '?' + urllib.parse.urlencode(query)
    with opener(urllib.request.Request(url), timeout=30) as response:
        body = json.load(response)
    return body.get('token') or body.get('access_token')


def manifest(image, opener=urllib.request.urlopen):
    """The manifest or index the image's tag or digest resolves to."""
    registry, repo, ref = reference(image)
    url = f'https://{registry}/v2/{repo}/manifests/{ref}'
    headers = {'Accept': MANIFEST_TYPES}
    try:
        with opener(urllib.request.Request(url, headers=headers), timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        challenge = error.headers.get('WWW-Authenticate', '')
        if error.code != 401 or not challenge.lower().startswith('bearer'):
            raise
        headers['Authorization'] = 'Bearer ' + bearer_token(challenge, repo, opener)
    with opener(urllib.request.Request(url, headers=headers), timeout=30) as response:
        return json.load(response)


def platform_problem(document):
    """Why the nodes cannot pull this manifest, or None.

    A single-image manifest names no platform without fetching its config, so
    it passes; only an index can be checked for the nodes' entry.
    """
    if 'manifests' not in document:
        return None
    found = {
        f'{p.get("os")}/{p.get("architecture")}'
        for p in (m.get('platform') or {} for m in document['manifests'])
    }
    if NODE_PLATFORM in found:
        return None
    listed = ', '.join(sorted(found - {'unknown/unknown'})) or 'no images at all'
    return f'the index has no {NODE_PLATFORM} image ({listed})'


def check_platform(image):
    """Summary lines and whether the nodes cannot pull the image."""
    try:
        problem = platform_problem(manifest(image))
    except urllib.error.HTTPError as error:
        problem = f'the registry answers {error.code}' if error.code == 404 else None
        if not problem:
            print(f'::warning title={image}::manifest lookup failed: {error}')
            return [], False
    except (urllib.error.URLError, OSError, ValueError, KeyError) as error:
        print(f'::warning title={image}::manifest lookup failed: {error}')
        return [], False
    if not problem:
        return [], False
    print(f'::error title={image}::not pullable: {problem}')
    return [f'- `{image}`: not pullable, {problem}\n'], True


def fixable_criticals(image):
    """Set of (CVE, package) pairs with a fix, CRITICAL only."""
    result = subprocess.run(
        [
            'trivy',
            'image',
            '--quiet',
            '--severity',
            'CRITICAL',
            '--ignore-unfixed',
            '--scanners',
            'vuln',
            '--disable-telemetry',
            '--skip-version-check',
            '--format',
            'json',
            image,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(f'::warning title={image}::trivy failed: {result.stderr.strip()[-400:]}')
        return None
    report = json.loads(result.stdout or '{}')
    return {
        (v['VulnerabilityID'], v['PkgName'])
        for r in report.get('Results') or []
        for v in r.get('Vulnerabilities') or []
    }


def scan(image, old_image):
    """Summary lines for one changed image; True when it carries a new critical."""
    new = fixable_criticals(image)
    if new is None:
        return [f'- `{image}`: scan failed, see the log\n'], False
    old = (fixable_criticals(old_image) if old_image else None) or set()
    fresh = sorted(new - old)
    line = f'- `{image}`: {len(new)} fixable critical'
    line += f', {len(fresh)} new' if old_image else ' (no previous image to compare)'
    lines = [line + '\n'] + [f'    - {cve} in `{pkg}`\n' for cve, pkg in fresh]
    if fresh:
        print(
            f'::error title={image}::{len(fresh)} fixable critical(s) '
            'the previous image did not have'
        )
    return lines, bool(fresh)


def main(argv):
    """Compare the two checkouts, scan what changed, write the job summary."""
    base_root, head_root = pathlib.Path(argv[1]), pathlib.Path(argv[2])
    globs = tuple(argv[3:]) or DEFAULT_GLOBS
    base, head = all_images(base_root, globs), all_images(head_root, globs)
    changed = sorted(head - base)
    summary = ['## Image scan\n', f'{len(head)} images referenced, {len(changed)} changed.\n']
    if not changed:
        summary.append('Nothing to scan.\n')
    by_repo = {}
    for image in base:
        by_repo.setdefault(repository(image), image)
    failed = False
    for image in changed:
        lines, broken = check_platform(image)
        if not broken:
            lines, broken = scan(image, by_repo.get(repository(image)))
        summary += lines
        failed = failed or broken
    text = ''.join(summary)
    print(text)
    if 'GITHUB_STEP_SUMMARY' in os.environ:
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as handle:
            handle.write(text)
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
