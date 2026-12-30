"""Render an offline ARC Buildah smoke Job for review. Never contacts a cluster."""

import argparse
import re
from pathlib import Path

import yaml

BUILD = r"""set -eu
cat /proc/self/attr/current
echo
buildah --version
work=$(mktemp -d)
cd "$work"
mkdir root
cp --parents /usr/bin/true $(ldd /usr/bin/true | grep -oE '/[^ ]+') root
printf 'FROM scratch\nCOPY root /\nRUN ["/usr/bin/true"]\n' > Containerfile
buildah --storage-driver vfs build --pull=never -t localhost/arc-smoke .
buildah --storage-driver vfs inspect --type image localhost/arc-smoke >/dev/null
"""


def job(worker, image):
    inventory = yaml.safe_load(Path('ansible/inventory.yaml').read_text())
    groups = inventory['all']['children']['k8s_nodes']['children']
    if worker not in groups['workers']['hosts'] or worker in groups['control_plane']['hosts']:
        raise ValueError('expected an inventory worker')
    if not re.fullmatch(r'quay\.io/buildah/stable(?::[\w.-]+)?@sha256:[a-f0-9]{64}', image):
        raise ValueError('expected a digest-pinned Buildah image from the workflow')
    template = Path('payload/platform/arc-runners/job-pod-template.yaml')
    spec = yaml.safe_load(yaml.safe_load(template.read_text())['data']['template.yaml'])['spec']
    (container,) = spec['containers']
    if container['name'] != '$job':
        raise ValueError('unexpected ARC job template')
    container.update(
        name='build',
        image=image,
        command=['/bin/sh', '-c', BUILD],
        env=[
            {'name': 'BUILDAH_ISOLATION', 'value': 'chroot'},
            {'name': 'STORAGE_DRIVER', 'value': 'vfs'},
        ],
    )
    container['resources']['limits'] = {'memory': '1Gi', 'ephemeral-storage': '6Gi'}
    spec.update(
        automountServiceAccountToken=False,
        restartPolicy='Never',
        nodeSelector={'kubernetes.io/hostname': worker, 'kubernetes.io/arch': 'amd64'},
        affinity={
            'nodeAffinity': {
                'requiredDuringSchedulingIgnoredDuringExecution': {
                    'nodeSelectorTerms': [
                        {
                            'matchExpressions': [
                                {
                                    'key': 'node-role.kubernetes.io/control-plane',
                                    'operator': 'DoesNotExist',
                                },
                            ]
                        }
                    ],
                }
            }
        },
    )
    return {
        'apiVersion': 'batch/v1',
        'kind': 'Job',
        'metadata': {'name': 'arc-selinux-smoke', 'namespace': 'arc-jobs'},
        'spec': {
            'backoffLimit': 0,
            'activeDeadlineSeconds': 180,
            'ttlSecondsAfterFinished': 600,
            'template': {'spec': spec},
        },
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('worker')
    parser.add_argument('image')
    args = parser.parse_args()
    try:
        print(yaml.safe_dump(job(args.worker, args.image), sort_keys=False))
    except ValueError as exc:
        parser.error(str(exc))
