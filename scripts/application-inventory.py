#!/usr/bin/env python3
"""Compare Application inventories using the Argo CD version each tree deploys."""

import argparse
import json
import re
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = Path('payload/platform/monitoring/argocd-inventory.yaml')
RETIREMENTS = Path('.github/application-retirements.yaml')
SETS = {
    'platform': 'payload/argocd/applicationset-platform.yaml',
    'apps': 'payload/workloads/applicationset.yaml',
}
HANDOVERS = {'argocd/argocd', 'argocd/workloads'}


def read_yaml(path):
    return yaml.safe_load(path.read_text())


def source_contract(tree):
    config = next(yaml.safe_load_all((tree / CONTRACT).read_text()))
    return yaml.safe_load(config['data']['sources.yaml'])


def run(*args):
    result = subprocess.run(args, check=False, text=True, capture_output=True)
    if result.returncode:
        raise ValueError(f'{args[0]}: {result.stderr.strip()}')
    return result.stdout


def argo_version(tree):
    chart = next(
        source
        for source in read_yaml(tree / 'payload/argocd/application.yaml')['spec']['sources']
        if source.get('chart') == 'argo-cd'
    )
    values = read_yaml(tree / 'payload/argocd/values.yaml')
    images = [values.get(key, {}).get('image', {}) for key in ('global', 'applicationSet')]
    if any(image.get('digest') or image.get('repository') for image in images):
        raise ValueError(
            'Cannot infer the ApplicationSet implementation from a custom Argo CD image'
        )
    version = next((image['tag'] for image in reversed(images) if image.get('tag')), None)
    if version is None:
        version = yaml.safe_load(
            run(
                'helm',
                'show',
                'chart',
                chart['chart'],
                '--repo',
                chart['repoURL'],
                '--version',
                chart['targetRevision'],
            )
        )['appVersion']
    if not re.fullmatch(r'v\d+\.\d+\.\d+', version):
        raise ValueError(f'Cannot build ApplicationSet fixtures for Argo CD {version!r}')
    config = values.get('configs', {}).get('params', {})
    new_globbing = str(
        config.get('applicationsetcontroller.enable.new.git.file.globbing', False)
    ).lower()
    return version, new_globbing


def build_generator(version, cache):
    source = cache / version
    if not (source / 'go.mod').exists():
        with tempfile.TemporaryDirectory(dir=cache) as staging:
            url = f'https://codeload.github.com/argoproj/argo-cd/tar.gz/refs/tags/{version}'
            with (
                urllib.request.urlopen(url, timeout=60) as response,
                tarfile.open(fileobj=response, mode='r|gz') as archive,
            ):
                archive.extractall(staging, filter='data')
            (Path(staging) / f'argo-cd-{version.removeprefix("v")}').rename(source)
    binary = cache / f'generate-{version}'
    subprocess.run(
        [
            'go',
            '-C',
            source,
            'build',
            '-mod=readonly',
            '-o',
            binary,
            ROOT / 'scripts/applicationset-inventory.go',
        ],
        check=True,
    )
    return binary


def identity(app):
    return f'{app["metadata"]["namespace"]}/{app["metadata"]["name"]}'


def expected_paths(checkout, source):
    expected = []
    for pattern in source['paths']:
        paths = sorted(checkout.glob(pattern))
        if not paths:
            raise ValueError(f'{checkout}: expected inventory path {pattern!r} matched no files')
        expected.extend(paths)
    return expected


def effective_fields(app):
    meta = app['metadata']
    return {
        'labels': meta.get('labels') or {},
        'annotations': meta.get('annotations') or {},
        'finalizers': sorted(meta.get('finalizers') or []),
        'spec': app['spec'],
    }


def inventory(tree, workloads, contract, binary, new_globbing):
    result = {}
    for owner, checkout in [('platform', tree), ('apps', workloads)]:
        source = contract[owner]
        set_path = tree / SETS[owner]
        paths = expected_paths(checkout, source)
        output = json.loads(
            run(binary, set_path, checkout, source['repo'], 'HEAD', new_globbing, *paths)
        )
        expected = {}
        for path, app in zip(paths, output['declared'], strict=True):
            if app.get('kind') != 'Application':
                raise ValueError(f'{path}: expected an Application')
            key = identity(app)
            if key in expected:
                raise ValueError(f'{path}: duplicate expected Application {key}')
            expected[key] = app
        if owner == 'platform' and HANDOVERS - expected.keys():
            raise ValueError(
                f'{tree}: missing platform handovers {sorted(HANDOVERS - expected.keys())}'
            )
        set_owner = identity(read_yaml(set_path))
        actual = {}
        for app in output['generated'] or []:
            key = identity(app)
            if key in actual or key in result:
                raise ValueError(f'{set_owner}: duplicate generated Application {key}')
            actual[key] = {'owner': set_owner, **effective_fields(app)}
        if actual.keys() != expected.keys():
            raise ValueError(
                f'{set_owner}: missing {sorted(expected.keys() - actual.keys())}; '
                f'unexpected {sorted(actual.keys() - expected.keys())}'
            )
        for key, app in expected.items():
            declared = effective_fields(app)
            changed = sorted(
                field for field, value in declared.items() if value != actual[key][field]
            )
            if changed:
                raise ValueError(
                    f'{set_owner}: {key} differs from its declaration: {", ".join(changed)}'
                )
        result.update(actual)
    return result


def retirements(tree):
    path = tree / RETIREMENTS
    return (read_yaml(path) or {}) if path.is_file() else {}


def compare(base, proposed, base_retirements, proposed_retirements):
    removed = {}
    for key, old in sorted(base.items()):
        new = proposed.get(key)
        if new is None or old['owner'] != new['owner']:
            removed[f'{old["owner"]}:{key}'] = new is None
        if new is None:
            continue
        changes = [
            field
            for field in ('owner', 'labels', 'annotations', 'finalizers')
            if old[field] != new[field]
        ]
        changes.extend(
            f'spec.{field}'
            for field in sorted(old['spec'].keys() | new['spec'].keys())
            if old['spec'].get(field) != new['spec'].get(field)
        )
        if changes:
            print(f'Changed {key}: {", ".join(changes)}')
    for key in sorted(proposed.keys() - base.keys()):
        print(f'Added {key} ({proposed[key]["owner"]})')
    approved = {
        key
        for key, reason in proposed_retirements.items()
        if isinstance(reason, str) and reason.strip() and reason != base_retirements.get(key)
    }
    for key in sorted(removed.keys() & approved):
        print(f'{"Retired" if removed[key] else "Transferred"} {key}: {proposed_retirements[key]}')
    if removed.keys() != approved:
        raise ValueError(
            f'Missing explicit retirement in {RETIREMENTS}: {sorted(removed.keys() - approved)}; '
            f'unused new retirements: {sorted(approved - removed.keys())}'
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', type=Path, required=True, help='checkout of the target branch')
    parser.add_argument('--workloads', type=Path, required=True, help='checkout of homelab-apps')
    parser.add_argument('--base-workloads', type=Path, help='compare two workload snapshots')
    parser.add_argument('--cache', type=Path, default=ROOT / 'output/application-inventory')
    args = parser.parse_args()
    contract = source_contract(ROOT)
    cache = args.cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    versions = {}
    snapshots = []
    for tree, workloads in [
        (args.base.resolve(), args.base_workloads or args.workloads),
        (ROOT, args.workloads),
    ]:
        version, globbing = argo_version(tree)
        if version not in versions:
            versions[version] = build_generator(version, cache)
        print(f'Checking {tree} with Argo CD {version}', flush=True)
        tree_contract = source_contract(tree) if (tree / CONTRACT).is_file() else contract
        snapshots.append(
            inventory(tree, workloads.resolve(), tree_contract, versions[version], globbing)
        )
    compare(*snapshots, retirements(args.base), retirements(ROOT))
    print(f'Validated {len(snapshots[1])} generated Applications')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error
