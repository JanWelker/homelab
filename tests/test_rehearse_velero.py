"""Exercise the NAS rehearsal without Kubernetes, credentials or an actual PVC."""

import runpy
from pathlib import Path
from unittest.mock import patch

import pytest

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
