"""Exercise the deployment-host archive checks without using a kubeconfig or S3 keys."""

import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
with pytest.MonkeyPatch.context() as patch:
    patch.syspath_prepend(ROOT / 'scripts')
    CHECK = runpy.run_path(str(ROOT / 'scripts/check-db-archive.py'))
EXCLUDE = 'velero.io/exclude-from-backup'
NAME = 'obc-authentik-db-archive'
OWNER = f'{NAME}-fixture'


def test_database_job_has_only_the_claim_keys_and_a_separate_network_identity():
    job = CHECK['probe']('authentik', 'eu-central-1', OWNER, ['loki', 'offsite'])
    assert job['metadata']['namespace'] == 'authentik'
    assert job['metadata']['labels'] == {EXCLUDE: 'true'}
    spec = job['spec']
    assert spec['backoffLimit'] == 0 and spec['ttlSecondsAfterFinished'] > 0
    template = spec['template']
    assert template['metadata']['labels'] == {
        EXCLUDE: 'true',
        'cnpg.io/cluster': 'db-archive-check',
    }
    pod = template['spec']
    assert pod['automountServiceAccountToken'] is False
    assert not {'hostNetwork', 'serviceAccountName', 'initContainers'} & pod.keys()
    assert all('emptyDir' in v for v in pod['volumes'])
    assert pod['securityContext']['runAsNonRoot']
    [container] = pod['containers']
    assert 'envFrom' not in container
    assert container['securityContext']['allowPrivilegeEscalation'] is False
    env = {v['name']: v.get('value') for v in container['env']}
    refs = [
        v['valueFrom']['secretKeyRef']
        for v in container['env']
        if v['name'].startswith('AWS_') and 'valueFrom' in v
    ]
    assert refs == [
        {'name': 'db-archive', 'key': 'AWS_ACCESS_KEY_ID'},
        {'name': 'db-archive', 'key': 'AWS_SECRET_ACCESS_KEY'},
    ]
    assert env['BUCKET'] == 'authentik-db' and env['OTHERS'] == 'loki offsite'
    assert env['REQUIRE_EMPTY'] == 'true'
    assert env['EXPECTED_OWNER'] == OWNER
    assert env['S3_ENDPOINT'] == 'https://s3.infra.k8s.wlkr.ch'
    assert env['AWS_EC2_METADATA_DISABLED'] == 'true'
    assert env['AWS_REQUEST_CHECKSUM_CALCULATION'] == 'when_required'
    assert 'check_empty' in container['command'][-1]


@pytest.fixture
def resources():
    path = ROOT / 'payload/platform/authentik'
    docs = list(yaml.safe_load_all((path / 'backup.yaml').read_text()))
    claim = next(d for d in docs if d['kind'] == 'ObjectBucketClaim')
    store = next(d for d in docs if d['kind'] == 'ObjectStore')
    claim['metadata']['uid'] = 'fixture'
    claim['spec']['objectBucketName'] = NAME
    claim['status'] = {'phase': 'Bound'}
    legacy = 'rook-ceph-object-user-object-store-authentik.db'
    store['spec']['configuration'].update(
        destinationPath='s3://offsite/authentik.db/',
        s3Credentials={
            'accessKeyId': {'name': legacy, 'key': 'AccessKey'},
            'secretAccessKey': {'name': legacy, 'key': 'SecretKey'},
        },
    )
    return {
        'objectbucketclaims.objectbucket.io': claim,
        'objectbuckets.objectbucket.io': {
            'status': {'phase': 'Bound'},
            'spec': {
                'claimRef': {'uid': 'fixture'},
                'reclaimPolicy': 'Retain',
                'additionalState': {'cephUser': OWNER},
                'endpoint': {'bucketName': 'authentik-db'},
            },
        },
        'configmap': {
            'metadata': {'ownerReferences': [{'controller': True, 'uid': 'fixture'}]},
            'data': {'BUCKET_NAME': 'authentik-db'},
        },
        'objectstores.barmancloud.cnpg.io': store,
        'clusters.postgresql.cnpg.io': yaml.safe_load((path / 'database.yaml').read_text()),
        'storageclass': {'parameters': {'region': 'eu-central-1'}},
    }


def secret_response(cmd, failure, jobs):
    assert cmd[2:5] == ('db-archive', '-n', 'authentik')
    assert cmd[6] == CHECK['SECRET_METADATA'] and '.data' not in cmd[6]
    if cmd[0] == 'patch':
        assert '--dry-run=server' in cmd and '--type=json' in cmd
        assert json.loads(cmd[-1])[1] == {
            'op': 'remove',
            'path': '/metadata/labels/velero.io~1exclude-from-backup',
        }
        if failure == 'update':
            return '17 fixture'
    if failure == 'changed' and jobs:
        return '18 fixture true'
    return '17 fixture false' if failure == 'label' else '17 fixture true'


def inventory_response(cmd, failure):
    assert cmd[1:5] == ('deploy/rook-ceph-tools', '--', 'radosgw-admin', 'bucket')
    for field in ('realm', 'zonegroup', 'zone'):
        assert f'--rgw-{field}=object-store' in cmd
    if cmd[5] == 'list':
        return '[]' if failure == 'inventory' else '["offsite","loki","authentik-db","x-db"]'
    assert cmd[5:7] == ('stats', '--bucket=authentik-db')
    return json.dumps({'bucket': 'authentik-db', 'owner': 'wrong' if failure == 'rgw' else OWNER})


def job_response(failure):
    uid = 'different' if failure == 'replacement' else 'job-uid'
    outcome = 'Failed' if failure == 'job' else 'Complete'
    return json.dumps(
        {
            'metadata': {'uid': uid},
            'status': {'succeeded': 1, 'conditions': [{'type': outcome, 'status': 'True'}]},
        }
    )


@pytest.mark.parametrize(
    'failure',
    [
        '',
        'read-only',
        'claim',
        'coverage',
        'binding',
        'owner',
        'configmap',
        'label',
        'update',
        'inventory',
        'rgw',
        'endpoint',
        'active',
        'writer',
        'selector',
        'cluster',
        'job',
        'replacement',
        'changed',
    ],
)
def test_operator_checks(resources, failure, capsys):
    claim = resources['objectbucketclaims.objectbucket.io']
    ob = resources['objectbuckets.objectbucket.io']['spec']
    config = resources['objectstores.barmancloud.cnpg.io']['spec']['configuration']
    match failure:
        case 'claim':
            claim['status']['phase'] = 'Pending'
        case 'coverage':
            claim['metadata']['labels'] = {EXCLUDE: 'true'}
        case 'binding':
            ob['reclaimPolicy'] = 'Delete'
        case 'owner':
            ob['additionalState']['cephUser'] = 'someone-else'
        case 'configmap':
            resources['configmap']['data']['BUCKET_NAME'] = 'other'
        case 'endpoint':
            config['endpointURL'] = 'https://other.example'
        case 'active':
            config['destinationPath'] = 's3://authentik-db/'
        case 'selector':
            config['s3Credentials']['accessKeyId']['name'] = 'db-archive'
        case 'writer':
            resources['clusters.postgresql.cnpg.io']['spec']['plugins'] = []
    jobs = []

    def kubectl(*cmd, body=None):
        if cmd[0] == '-n':
            assert cmd[1] == ('rook-ceph' if cmd[2] == 'exec' else 'authentik')
            cmd = cmd[2:]
        if cmd[1] == 'secret':
            return secret_response(cmd, failure, jobs)
        if cmd[0] == 'exec':
            return inventory_response(cmd, failure)
        if cmd[0] == 'create':
            assert cmd[1:] == ('-f', '-', '-o', 'jsonpath={.metadata.name}{" "}{.metadata.uid}')
            jobs.append(body)
            return 'db-archive-check-test job-uid'
        assert cmd[0] == 'get'
        if cmd[1:3] == ('clusters.postgresql.cnpg.io', 'db-archive-check'):
            return 'db-archive-check' if failure == 'cluster' else ''
        if cmd[1:3] == ('job.batch', 'db-archive-check-test'):
            return job_response(failure)
        return json.dumps(resources[cmd[1]])

    if failure in {'', 'read-only'}:
        CHECK['check'](kubectl, 'authentik', not failure)
    else:
        with pytest.raises(SystemExit, match='STOP'):
            CHECK['check'](kubectl, 'authentik', True)
    assert len(jobs) == int(failure in {'', 'job', 'changed', 'replacement'})
    if jobs:
        others = ['loki', 'offsite', 'x-db']
        assert jobs[0] == CHECK['probe']('authentik', 'eu-central-1', OWNER, others)
    output = capsys.readouterr().out
    assert ('cleanup OK' in output) == (not failure)
    assert 'fixture' not in output


def test_wait_for_terminal_job_condition(monkeypatch):
    responses = iter(
        [
            '',
            'db-archive-check-test job-uid',
            '{"metadata":{"uid":"job-uid"},"status":{"succeeded":1}}',
            job_response(''),
        ]
    )
    monkeypatch.setattr('time.sleep', lambda _: None)
    CHECK['run_probe'](lambda *a, **kw: next(responses), 'authentik', 'eu-central-1', OWNER, [])
    assert next(responses, None) is None


def test_wrong_context_stops_before_lookup(monkeypatch):
    monkeypatch.setattr(sys, 'argv', ['check', 'authentik', '--context', 'expected', '--probe'])
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: 'different\n')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected call'))
    with pytest.raises(SystemExit, match='current kubectl context'):
        CHECK['main']()
