#!/usr/bin/env python3
"""Render standalone recovery manifests from one committed homelab revision."""

import argparse
import pathlib
import re
import subprocess
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
REPO = 'https://github.com/JanWelker/homelab.git'
FENCE = 'homelab-recovery'
REVISION_ANNOTATION = 'homelab.wlkr.ch/recovery-revision'
PLATFORM = (
    'coredns',
    'kube-vip',
    'kubelet-csr-approver',
    'prometheus-operator-crds',
    'rook-ceph-operator',
    'rook-ceph-cluster',
    'rook-ceph',
    'snapshot-controller',
    'gateway-api',
    'external-secrets',
    'openbao',
    'cloudnative-pg',
    'security-profiles-operator',
    'backup',
)
# Include individual files in mixed directories. Adding a file to the normal
# Application does not add it to recovery.
INCLUDES = {
    'rook-ceph': ('csi-driver.yaml', 'csi-rbac.yaml', 'httproute.yaml', 'offsite-reader.yaml'),
    'backup': ('buckets.yaml', 'volumesnapshotclass.yaml'),
    'authentik': (
        'blueprints-workloads.yaml',
        'blueprints.yaml',
        'branding.yaml',
        'httproute.yaml',
        'podmonitor.yaml',
        'referencegrant.yaml',
        'secrets-advent-wollbi.yaml',
        'secrets-dependency-track.yaml',
        'secrets-fest-wollbi.yaml',
        'secrets-vaultwarden.yaml',
    ),
}
STAGED_PREFIX = 'recovery-source'


class ManifestDumper(yaml.SafeDumper):
    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, indentless=False)


def git(*args):
    result = subprocess.run(['git', *args], cwd=ROOT, capture_output=True, text=True, check=True)
    return result.stdout


def verify_revision(revision):
    # A tree or tag object is not a commit, even if it has a full object ID.
    if (
        not re.fullmatch(r'[0-9a-f]{40}', revision)
        or git('cat-file', '-t', revision).strip() != 'commit'
    ):
        raise ValueError('revision must be the full SHA of a local homelab commit')


def read_yaml(revision, path):
    return list(yaml.safe_load_all(git('show', f'{revision}:{path}')))


def one_doc(documents, api, kind, name):
    [document] = [
        doc
        for doc in documents
        if (doc['apiVersion'], doc['kind'], doc['metadata']['name']) == (api, kind, name)
    ]
    return document


def application(revision, name):
    path = f'payload/platform/{name}'
    [doc] = read_yaml(revision, f'{path}/application.yaml')
    if (
        doc['apiVersion'] != 'argoproj.io/v1alpha1'
        or doc['kind'] != 'Application'
        or doc['metadata']['name'] != name
        or doc['metadata']['namespace'] != 'argocd'
        or doc['spec']['destination']['server'] != 'https://kubernetes.default.svc'
        or doc['spec']['project'] != 'infra'
    ):
        raise ValueError(f'{name}: unexpected canonical Application identity or destination')
    doc['metadata'].pop('finalizers', None)
    doc['metadata'].setdefault('annotations', {})[REVISION_ANNOTATION] = revision
    spec = doc['spec']
    spec['syncPolicy']['automated'] = {'prune': False, 'selfHeal': True}
    sources = spec.get('sources') or [spec['source']]
    for source in sources:
        if 'chart' in source:
            if not re.fullmatch(r'v?[0-9]+\.[0-9]+\.[0-9]+', str(source['targetRevision'])):
                raise ValueError(f'{name}: unpinned chart source')
        elif source['repoURL'] == REPO:
            source['targetRevision'] = revision
        elif not re.fullmatch(r'([0-9a-f]{40}|v[0-9]+\.[0-9]+\.[0-9]+)', source['targetRevision']):
            raise ValueError(f'{name}: unpinned external Git source')
    if name in INCLUDES:
        [source] = [source for source in sources if source.get('path') == path]
        for filename in INCLUDES[name]:
            read_yaml(revision, f'{path}/{filename}')  # Refuse an incomplete include list.
        source['directory']['include'] = '{' + ','.join(INCLUDES[name]) + '}'
    if name == 'velero':
        [source] = sources
        values = source['helm']['valuesObject']
        config = values['configuration']
        [location] = config['backupStorageLocation']
        if (location['bucket'], location['prefix']) != ('offsite', 'backup.velero'):
            raise ValueError('Velero source is not the pulled offsite backup layout')
        # The normal private listener and its certificate are outside the recovery allowlist.
        storage = location['config']
        storage['s3Url'] = storage.pop('publicUrl', storage['s3Url'])
        if storage['s3Url'] != 'https://s3.infra.k8s.wlkr.ch':
            raise ValueError('expected the scratch Gateway as the recovery S3 endpoint')
        values['schedules'] = {}
        del config['extraEnvVars']
        config['defaultBackupStorageLocation'] = 'recovery'
        location.update(
            name='recovery',
            prefix=f'{STAGED_PREFIX}/backup.velero',
            accessMode='ReadOnly',
            credential={'name': 'recovery-s3', 'key': 'cloud'},
        )
    return doc


def fence(revision):
    names = [*PLATFORM, 'velero', 'authentik']
    admission = 'admissionregistration.k8s.io/v1'
    return [
        {
            'apiVersion': admission,
            'kind': 'ValidatingAdmissionPolicy',
            'metadata': {'name': FENCE},
            'spec': {
                'failurePolicy': 'Fail',
                'matchConstraints': {
                    'resourceRules': [
                        {
                            'apiGroups': ['argoproj.io'],
                            'apiVersions': ['v1alpha1'],
                            'operations': ['CREATE', 'UPDATE'],
                            'resources': ['applications', 'applicationsets'],
                        }
                    ]
                },
                'validations': [
                    {
                        'expression': (
                            "request.resource.resource == 'applications' && "
                            "request.namespace == 'argocd' && "
                            f'object.metadata.name in {names!r} && '
                            'has(object.metadata.annotations) && '
                            f"object.metadata.annotations['{REVISION_ANNOTATION}']"
                            f" == '{revision}' && "
                            '!has(object.metadata.ownerReferences) && '
                            "(request.operation == 'CREATE' || object.spec == oldObject.spec)"
                        ),
                        'message': (
                            'Normal GitOps and Application spec changes are fenced during recovery'
                        ),
                    }
                ],
            },
        },
        {
            'apiVersion': admission,
            'kind': 'ValidatingAdmissionPolicyBinding',
            'metadata': {'name': FENCE},
            'spec': {'policyName': FENCE, 'validationActions': ['Deny']},
        },
    ]


def render(revision, stage):
    verify_revision(revision)
    if stage == 'namespaces':
        namespaces = {'argocd', 'authentik'} | {
            application(revision, name)['spec']['destination']['namespace'] for name in PLATFORM
        }
        documents = read_yaml(revision, 'payload/platform/security/pod-security.yaml')
        return [one_doc(documents, 'v1', 'Namespace', name) for name in sorted(namespaces)]
    if stage == 'fence':
        return fence(revision)
    if stage == 'platform':
        return [application(revision, name) for name in PLATFORM]
    if stage == 'repo-secret':
        return [
            one_doc(
                read_yaml(revision, 'payload/platform/backup/velero-repo-credentials.yaml'),
                'external-secrets.io/v1',
                'ExternalSecret',
                'velero-repo-credentials',
            )
        ]
    if stage == 'identity':
        secret = one_doc(
            read_yaml(revision, 'payload/platform/authentik/secrets.yaml'),
            'external-secrets.io/v1',
            'ExternalSecret',
            'authentik-secrets',
        )
        return [secret, application(revision, 'authentik')]
    if stage == 'velero':
        return [application(revision, 'velero')]
    raise ValueError(f'unknown recovery stage: {stage}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('revision', help='full SHA of the selected platform commit')
    parser.add_argument(
        'stage', choices=('namespaces', 'fence', 'platform', 'repo-secret', 'velero', 'identity')
    )
    args = parser.parse_args()
    try:
        manifests = render(args.revision, args.stage)
        output = yaml.dump_all(
            manifests, Dumper=ManifestDumper, explicit_start=True, sort_keys=False
        )
    except (
        KeyError,
        OSError,
        TypeError,
        ValueError,
        subprocess.CalledProcessError,
        yaml.YAMLError,
    ) as error:
        parser.exit(1, f'recovery render failed: {error}\n')
    sys.stdout.write(output)


if __name__ == '__main__':
    main()
