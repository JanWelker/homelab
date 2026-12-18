"""Recovery ownership and restore stages are testable without a cluster."""

import importlib.util
import pathlib
import shutil
import subprocess
import sys

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / 'scripts' / 'render-recovery.py'
spec = importlib.util.spec_from_file_location('render_recovery', SCRIPT)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)


@pytest.fixture(scope='module')
def revision():
    if not shutil.which('git'):
        pytest.skip('the server dry-run job has a Git checkout; the slim lint container does not')
    return recovery.git('rev-parse', 'HEAD').strip()


def test_namespace_stage_reuses_the_pod_security_labels_required_by_restore(revision):
    namespaces = recovery.render(revision, 'namespaces')
    levels = {
        doc['metadata']['name']: doc['metadata']['labels']['pod-security.kubernetes.io/enforce']
        for doc in namespaces
    }
    for name in ('backup', 'rook-ceph', 'security-profiles-operator'):
        assert levels[name] == 'privileged'
    assert levels['openbao'] == 'restricted'
    assert 'node-exporter' not in levels


def test_platform_excludes_normal_owners_writers_and_consumers(revision):
    apps = recovery.render(revision, 'platform')
    assert {app['metadata']['name'] for app in apps} == {
        'backup',
        'cloudnative-pg',
        'coredns',
        'external-secrets',
        'gateway-api',
        'kube-vip',
        'kubelet-csr-approver',
        'openbao',
        'prometheus-operator-crds',
        'rook-ceph',
        'rook-ceph-cluster',
        'rook-ceph-operator',
        'security-profiles-operator',
        'snapshot-controller',
    }
    for app in apps:
        assert app['kind'] == 'Application'
        assert not app['metadata'].get('ownerReferences')
        assert not app['metadata'].get('finalizers')
        assert app['metadata']['annotations'][recovery.REVISION_ANNOTATION] == revision
        policy = app['spec']['syncPolicy']
        assert policy['automated'] == {'prune': False, 'selfHeal': True}
        assert policy['retry']['limit'] > 0
        for source in app['spec'].get('sources') or [app['spec']['source']]:
            if source['repoURL'] == recovery.REPO:
                assert source['targetRevision'] == revision
    backup = next(app for app in apps if app['metadata']['name'] == 'backup')
    assert (
        backup['spec']['source']['directory']['include']
        == '{buckets.yaml,volumesnapshotclass.yaml}'
    )


def test_fence_is_bound_and_gates_ownership_and_revision(revision):
    policy, binding = recovery.render(revision, 'fence')
    assert binding['spec']['policyName'] == policy['metadata']['name']
    assert binding['spec']['validationActions'] == ['Deny']
    assert policy['spec']['failurePolicy'] == 'Fail'
    [rule] = policy['spec']['matchConstraints']['resourceRules']
    assert set(rule['resources']) == {'applications', 'applicationsets'}
    assert set(rule['operations']) == {'CREATE', 'UPDATE'}
    condition = policy['spec']['validations'][0]['expression']
    assert "request.resource.resource == 'applications'" in condition
    assert 'object.spec == oldObject.spec' in condition
    assert '!has(object.metadata.ownerReferences)' in condition
    assert f"['{recovery.REVISION_ANNOTATION}'] == '{revision}'" in condition
    assert "'workloads'" not in condition


def test_velero_reads_only_the_staged_nas_copy(revision):
    [password] = recovery.render(revision, 'repo-secret')
    assert password['kind'] == 'ExternalSecret'
    assert password['spec']['data'][0]['remoteRef']['key'] == 'velero/repository'
    [velero] = recovery.render(revision, 'velero')
    values = velero['spec']['source']['helm']['valuesObject']
    assert values['schedules'] == {}
    assert values['deployNodeAgent'] is True
    config = values['configuration']
    assert 'extraEnvVars' not in config
    [location] = config['backupStorageLocation']
    assert location['name'] == config['defaultBackupStorageLocation'] == 'recovery'
    assert location['accessMode'] == 'ReadOnly'
    assert location['prefix'] == 'recovery-source/backup.velero'
    assert location['credential'] == {'name': 'recovery-s3', 'key': 'cloud'}
    assert location['config']['s3Url'] == 'https://s3.infra.k8s.wlkr.ch'


def test_restore_works_before_the_internal_listener_is_installed(monkeypatch, revision):
    read_yaml = recovery.read_yaml

    def migrated_chart(revision, path):
        [document] = read_yaml(revision, path)
        config = document['spec']['source']['helm']['valuesObject']['configuration']
        [location] = config['backupStorageLocation']
        location['config'].update(
            publicUrl='https://s3.infra.k8s.wlkr.ch',
            s3Url='https://rgw-backup.infra.k8s.wlkr.ch',
        )
        return [document]

    monkeypatch.setattr(recovery, 'read_yaml', migrated_chart)
    [velero] = recovery.render(revision, 'velero')
    config = velero['spec']['source']['helm']['valuesObject']['configuration']
    [location] = config['backupStorageLocation']
    assert location['config']['s3Url'] == 'https://s3.infra.k8s.wlkr.ch'
    assert 'publicUrl' not in location['config']


def test_identity_stage_cannot_create_a_database_or_rotate_its_secrets(revision):
    secret, app = recovery.render(revision, 'identity')
    assert (secret['kind'], secret['metadata']['name']) == ('ExternalSecret', 'authentik-secrets')
    [source] = [source for source in app['spec']['sources'] if 'path' in source]
    included = source['directory']['include'].strip('{}').split(',')
    assert not {'database.yaml', 'backup.yaml', 'application.yaml', 'secrets.yaml'} & set(included)
    for filename in included:
        documents = recovery.read_yaml(revision, f'{source["path"]}/{filename}')
        assert {item['kind'] for item in documents} <= {
            'ConfigMap',
            'ExternalSecret',
            'HTTPRoute',
            'PodMonitor',
            'ReferenceGrant',
        }


@pytest.mark.parametrize('revision', ['HEAD', '-main', '0' * 40])
def test_invalid_inputs_never_emit_a_partial_manifest(revision):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), '--', revision, 'platform'], capture_output=True, check=False
    )
    assert result.returncode != 0
    assert not result.stdout
    assert b'recovery render failed' in result.stderr


def test_rejects_draft_or_incompatible_velero_layout(monkeypatch, revision):
    read_yaml = recovery.read_yaml

    def changed_chart(revision, path):
        [document] = read_yaml(revision, path)
        config = document['spec']['source']['helm']['valuesObject']['configuration']
        config['backupStorageLocation'][0]['bucket'] = 'backup-velero'
        return [document]

    monkeypatch.setattr(recovery, 'read_yaml', changed_chart)
    with pytest.raises(ValueError, match='pulled offsite backup layout'):
        recovery.render(revision, 'velero')
