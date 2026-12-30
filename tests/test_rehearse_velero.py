"""Exercise the NAS rehearsal without Kubernetes, credentials or an actual PVC."""

import json
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

REHEARSE = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'scripts/rehearse-velero.py'))
SOURCE, TARGET = REHEARSE['SOURCE'], REHEARSE['TARGET']


def transfer_fixture(upload, failure):
    if upload and failure == 'upload':
        return {'items': []}
    spec = {'sourceNamespace': SOURCE, 'backupStorageLocation': 'nas'}
    if upload:
        spec['sourcePVC'] = 'probe'
        if failure == 'location':
            spec['backupStorageLocation'] = 'default'
    else:
        spec['snapshotID'] = 'other' if failure == 'snapshot' else 'snapshot'
        target = SOURCE if failure == 'target' else TARGET
        spec['targetVolume'] = {'pvc': 'probe', 'namespace': target}
    status = {'phase': 'Completed', 'snapshotID': 'snapshot'}
    return {'items': [{'spec': spec, 'status': status}]}


@pytest.mark.parametrize(
    'failure', ['', 'unavailable', 'exists', 'upload', 'location', 'target', 'snapshot', 'bytes']
)
def test_scratch_round_trip(failure):
    created = {}

    def kubectl(*args, obj=None):
        if obj:
            assert args == ('create', '-f', '-')
            ns = obj['metadata'].get('namespace', obj['metadata']['name'])
            if failure == 'exists' and ns == TARGET:
                raise SystemExit('Namespace already exists')
            created[ns, obj['kind']] = obj
            return 'created'
        assert args[2:] == ('logs', 'check')
        return 'b' * 64 if args[1] == TARGET and failure == 'bytes' else 'a' * 64

    def get(ns, resource, *args):
        if resource.startswith('backupstoragelocations.'):
            bucket = 'backup-velero' if resource.endswith('/nas') else 'offsite'
            phase = 'Unavailable' if failure == 'unavailable' else 'Available'
            return {'spec': {'objectStorage': {'bucket': bucket}}, 'status': {'phase': phase}}
        if resource in ('datauploads.velero.io', 'datadownloads.velero.io'):
            assert ns == 'backup' and args[0] == '-l'
            return transfer_fixture(resource.startswith('datauploads'), failure)
        return {'status': {'phase': 'Succeeded' if resource == 'pod/check' else 'Completed'}}

    with patch.dict(REHEARSE['rehearse'].__globals__, kubectl=kubectl, get=get):
        if failure:
            with pytest.raises(SystemExit):
                REHEARSE['rehearse']()
        else:
            REHEARSE['rehearse']()
    if failure in {'unavailable', 'exists'}:
        assert ('backup', 'Backup') not in created
        return
    backup = created['backup', 'Backup']
    assert backup['spec']['storageLocation'] == 'nas' and backup['spec']['snapshotMoveData']
    assert backup['spec']['includedNamespaces'] == [SOURCE]
    excluded = {'pods', 'secrets', 'configauditreports.aquasecurity.github.io'}
    assert excluded <= set(backup['spec']['excludedResources'])
    for ns in [SOURCE, TARGET]:
        policy = created[ns, 'CiliumNetworkPolicy']['spec']
        assert policy['egressDeny'] == [{'toEntities': ['all']}]
        assert policy['ingressDeny'] == [{'fromEntities': ['all']}]
    if failure in {'upload', 'location'}:
        assert ('backup', 'Restore') not in created
        return
    restore = created['backup', 'Restore']['spec']
    assert restore['backupName'] == backup['metadata']['name']
    assert restore['includedNamespaces'] == [SOURCE]
    assert restore['namespaceMapping'] == {SOURCE: TARGET}
    if failure not in {'target', 'snapshot'}:
        reader = created[TARGET, 'Pod']['spec']
        assert reader['automountServiceAccountToken'] is False
        assert reader['containers'][0]['volumeMounts'][0]['readOnly'] is True


def daily_backup(failure):
    return {
        'metadata': {'labels': {'velero.io/schedule-name': 'velero-daily'}},
        'spec': {
            'storageLocation': 'default' if failure == 'ceph' else 'nas',
            'snapshotMoveData': True,
            'excludedNamespaces': [] if failure == 'history' else ['backup'],
        },
        'status': {
            'phase': 'Completed',
            'warnings': int(failure == 'backup-warning'),
            'expiration': '2000-01-01T00:00:00Z'
            if failure == 'expired'
            else '2099-01-01T00:00:00Z',
        },
    }


def database_transfer(source, name, run, failure):
    spec = {'sourceNamespace': source, 'backupStorageLocation': 'nas'}
    status = {'phase': 'Completed'}
    if run:
        spec['targetVolume'] = {'namespace': source if failure == 'mapping' else run, 'pvc': name}
        spec['snapshotID'] = 'wrong' if failure == 'snapshot' else name
        status['progress'] = {'bytesDone': 0 if failure == 'empty' else 1024}
    else:
        spec['sourcePVC'] = name
        status['snapshotID'] = name
    return {'spec': spec, 'status': status}


def database_claim(source, name, role, run, failure):
    return {
        'metadata': {
            'name': name,
            'labels': {
                'cnpg.io/cluster': f'{source}-db',
                'cnpg.io/pvcRole': 'PG_DATA',
                'cnpg.io/instanceRole': 'primary' if failure == 'ambiguous' else role,
                'velero.io/restore-name': 'other' if failure == 'foreign' else run,
                'velero.io/exclude-from-backup': 'false' if failure == 'unprotected' else 'true',
            },
        },
        'spec': {
            'volumeName': 'original' if failure == 'reuse' else f'pvc-{name}',
            'storageClassName': 'rook-ceph-block',
        },
        'status': {'phase': 'Bound'},
    }


@pytest.mark.parametrize(
    'failure',
    [
        '',
        'ceph',
        'history',
        'backup-warning',
        'expired',
        'missing',
        'mapping',
        'snapshot',
        'empty',
        'ambiguous',
        'foreign',
        'unprotected',
        'reuse',
        'available',
        'standby-reuse',
        'warning',
        'pod',
        'log',
    ],
)
def test_database_rehearsal(failure):
    source, backup = 'advent-wollbi', 'daily-one'
    # The primary need not be the first claim.
    claims = {'advent-wollbi-db-1': 'replica', 'advent-wollbi-db-2': 'primary'}
    created = {}

    def kubectl(*args, obj=None):
        if obj:
            assert args == ('create', '-f', '-')
            created[obj['kind']] = obj
            return 'created'
        if args[:2] == ('get', 'namespace'):
            return 'scratch-id'
        if args[:2] == ('get', 'pv'):
            return json.dumps(
                {
                    'items': [
                        {
                            'metadata': {'name': 'original'},
                            'spec': {
                                'claimRef': {'name': 'live'},
                                'storageClassName': 'rook-ceph-block',
                            },
                            'status': {'phase': 'Available' if failure == 'available' else 'Bound'},
                        }
                    ]
                }
            )
        assert args[1] == created['Namespace']['metadata']['name']
        if args[2] == 'wait':
            assert args[3:5] == ('--for=condition=Valid', 'ciliumnetworkpolicy/isolated')
            return 'ready'
        assert args[2:] == ('logs', 'check')
        return '' if failure == 'log' else 'PostgreSQL scratch recovery OK'

    def get(ns, resource, *args):
        if resource.startswith('backupstoragelocations.'):
            bucket = 'backup-velero' if resource.endswith('/nas') else 'offsite'
            return {'spec': {'objectStorage': {'bucket': bucket}}, 'status': {'phase': 'Available'}}
        if resource == f'backups.velero.io/{backup}':
            return daily_backup(failure)
        if resource == 'datauploads.velero.io':
            assert args == ('-l', f'velero.io/backup-name={backup}')
            names = [*claims, 'advent-wollbi-media'] if failure != 'missing' else []
            return {'items': [database_transfer(source, n, None, failure) for n in names]}
        run = created['Namespace']['metadata']['name']
        if resource in {f'restores.velero.io/{run}', 'pod/check', 'pvc/rebuilt'}:
            result = {'status': {'phase': 'Completed', 'warnings': int(failure == 'warning')}}
            if resource == 'pvc/rebuilt':
                assert ns == run
                volume = 'original' if failure == 'standby-reuse' else 'new'
                result = {'status': {'phase': 'Bound'}, 'spec': {'volumeName': volume}}
            elif resource == 'pod/check':
                assert ns == run
                result['status']['phase'] = 'Failed' if failure == 'pod' else 'Succeeded'
            return result
        if resource == 'datadownloads.velero.io':
            assert args == ('-l', f'velero.io/restore-name={run}')
            return {'items': [database_transfer(source, n, run, failure) for n in claims]}
        return database_claims(ns, run, resource, source, failure)

    fn = REHEARSE['rehearse_database']
    with patch.dict(fn.__globals__, kubectl=kubectl, get=get):
        if failure:
            with pytest.raises(SystemExit):
                fn(source, backup)
        else:
            fn(source, backup)
    if failure in {'ceph', 'history', 'backup-warning', 'expired', 'missing'}:
        assert not created
        return
    if failure == 'available':
        assert 'Restore' not in created
    else:
        check_database_resources(created, source, failure)


def database_claims(ns, run, resource, source, failure):
    assert ns == run and resource == 'pvc'
    return {
        'items': [
            database_claim(source, f'{source}-db-1', 'replica', run, failure),
            database_claim(source, f'{source}-db-2', 'primary', run, failure),
        ]
    }


def check_database_resources(created, source, failure):
    run = created['Namespace']['metadata']['name']
    assert run.startswith('nas-pg-advent-wollbi-')
    modifier = created['ConfigMap']
    assert modifier['metadata']['namespace'] == 'backup'
    assert modifier['metadata']['ownerReferences'][0]['uid'] == 'scratch-id'
    [rule] = yaml.safe_load(modifier['data']['rules.yaml'])['resourceModifierRules']
    assert rule['conditions'] == {'groupResource': 'persistentvolumeclaims'}
    patch_data = json.loads(rule['mergePatches'][0]['patchData'])
    assert patch_data['metadata']['labels']['velero.io/exclude-from-backup'] == 'true'
    assert created['Restore']['spec'] == {
        'backupName': 'daily-one',
        'includedNamespaces': [source],
        'namespaceMapping': {source: run},
        'includedResources': ['persistentvolumeclaims'],
        'includeClusterResources': False,
        'restorePVs': True,
        'resourceModifier': {'kind': 'ConfigMap', 'name': run},
        'labelSelector': {
            'matchLabels': {'cnpg.io/cluster': 'advent-wollbi-db', 'cnpg.io/pvcRole': 'PG_DATA'},
        },
    }
    assert created['CiliumNetworkPolicy']['spec']['egressDeny'] == [{'toEntities': ['all']}]
    if failure and failure not in {'pod', 'log'}:
        assert 'Pod' not in created
        return
    assert created['Pod']['metadata']['namespace'] == run
    pod = created['Pod']['spec']
    assert not pod['automountServiceAccountToken'] and not pod['enableServiceLinks']
    assert pod['activeDeadlineSeconds'] < 600
    assert pod['securityContext']['runAsNonRoot']
    assert {
        v['name']: v['persistentVolumeClaim']['claimName']
        for v in pod['volumes']
        if 'persistentVolumeClaim' in v
    } == {'primary': 'advent-wollbi-db-2', 'replica': 'advent-wollbi-db-1', 'rebuilt': 'rebuilt'}
    assert pod['volumes'][-1]['emptyDir']['medium'] == 'Memory'
    [container] = pod['containers']
    assert 'env' not in container and 'envFrom' not in container
    assert container['command'][-1] == source
    assert container['securityContext']['readOnlyRootFilesystem']


def test_umami_scratch_needs_only_the_primary():
    pod = REHEARSE['database_pod']('umami', {'primary': 'umami-db-1'})
    assert [v['name'] for v in pod['volumes']] == ['primary', 'work']
