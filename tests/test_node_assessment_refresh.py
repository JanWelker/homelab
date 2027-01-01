"""Exercise the script mounted by the CronJob against an in-memory Kubernetes API."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / 'payload/platform'
RENDERED = ROOT / 'output/rendered/trivy-operator.yaml'
MANIFEST = PLATFORM / 'trivy-operator/node-assessment-refresh.yaml'
OBJECTS = {obj['kind']: obj for obj in yaml.safe_load_all(MANIFEST.read_text())}
CRON = OBJECTS['CronJob']['spec']
JOB = CRON['jobTemplate']['spec']
POD = JOB['template']['spec']
NAMES = POD['containers'][0]['args']
GROUP = 'aquasecurity.github.io'
NOW = datetime(2026, 12, 30, 6, 17, tzinfo=UTC)


def node(name, ready_days=60):
    return {
        'metadata': {
            'name': name,
            'uid': f'uid-{name}',
            'labels': {'kubernetes.io/hostname': name},
        },
        'spec': {},
        'status': {
            'conditions': [
                {
                    'type': 'Ready',
                    'status': 'True',
                    'lastTransitionTime': (NOW - timedelta(days=ready_days)).isoformat(),
                }
            ]
        },
    }


def report(name, age=40, uid='old'):
    return {
        'apiVersion': f'{GROUP}/v1alpha1',
        'kind': 'ClusterInfraAssessmentReport',
        'metadata': {
            'name': f'node-{name}',
            'uid': uid,
            'resourceVersion': '123',
            'creationTimestamp': (NOW - timedelta(days=age)).isoformat(),
            'labels': {
                'app.kubernetes.io/managed-by': 'trivy-operator',
                'trivy-operator.resource.name': name,
                'trivy-operator.resource.kind': 'Node',
            },
            'ownerReferences': [
                {
                    'apiVersion': 'v1',
                    'kind': 'Node',
                    'name': name,
                    'uid': f'uid-{name}',
                    'controller': True,
                }
            ],
        },
        'report': {
            'scanner': {'name': 'Trivy', 'vendor': 'Aqua Security', 'version': 'test'},
            'checks': [
                {
                    'checkID': 'TEST',
                    'success': False,
                    'severity': 'HIGH',
                    'messages': ['private detail'],
                }
            ],
            'summary': {'criticalCount': 0, 'highCount': 1, 'mediumCount': 0, 'lowCount': 0},
        },
    }


@pytest.fixture
def job():
    script = ModuleType('refresh')
    exec(OBJECTS['ConfigMap']['data']['refresh.py'], script.__dict__)
    script.datetime = Mock(wraps=datetime)
    script.datetime.now.return_value = NOW
    script.time = Mock(monotonic=Mock(return_value=0))
    script.api = Mock()
    return script


OPERATOR = {
    'metadata': {'generation': 1},
    'spec': {
        'replicas': 1,
        'template': {
            'spec': {
                'containers': [
                    {
                        'name': 'trivy-operator',
                        'envFrom': [{'configMapRef': {'name': 'trivy-operator-config'}}],
                    }
                ]
            }
        },
    },
    'status': {
        'observedGeneration': 1,
        'replicas': 1,
        'updatedReplicas': 1,
        'availableReplicas': 1,
    },
}
CONFIG = {
    'data': {
        'OPERATOR_INFRA_ASSESSMENT_SCANNER_ENABLED': 'true',
        'OPERATOR_CONFIG_AUDIT_SCANNER_ENABLED': 'true',
    }
}


def error(status):
    return HTTPError('https://example.invalid', status, 'test', {}, None)


def deletes(job):
    return [(c.args[0], c.kwargs['delete']) for c in job.api.call_args_list if 'delete' in c.kwargs]


def test_canary_scope():
    assert NAMES == ['bragi']
    assert CRON['concurrencyPolicy'] == 'Forbid'
    assert JOB['backoffLimit'] == 0 and JOB['activeDeadlineSeconds'] > 1800
    assert POD['restartPolicy'] == 'Never'
    account = POD['serviceAccountName']
    for kind in ('Role', 'ClusterRole'):
        binding = OBJECTS[kind + 'Binding']
        assert binding['roleRef']['name'] == OBJECTS[kind]['metadata']['name']
        assert binding['subjects'] == [
            {'kind': 'ServiceAccount', 'name': account, 'namespace': 'trivy-system'}
        ]
    assert OBJECTS['ClusterRole']['rules'] == [
        {'apiGroups': [''], 'resources': ['nodes'], 'resourceNames': NAMES, 'verbs': ['get']},
        {
            'apiGroups': [GROUP],
            'resources': ['clusterinfraassessmentreports'],
            'resourceNames': [f'node-{n}' for n in NAMES],
            'verbs': ['get', 'delete'],
        },
    ]
    assert {
        (tuple(r['resources']), tuple(r['resourceNames']), tuple(r['verbs']))
        for r in OBJECTS['Role']['rules']
    } == {
        (('deployments',), ('trivy-operator',), ('get',)),
        (('configmaps',), ('trivy-operator-config',), ('get',)),
    }


def test_api_egress():
    path = PLATFORM / 'security/network-policies/trivy-system.yaml'
    policies = {
        obj['metadata']['name']: obj['spec'] for obj in yaml.safe_load_all(path.read_text())
    }
    labels = JOB['template']['metadata']['labels']
    (selector,) = policies['trivy-operator']['endpointSelector']['matchExpressions']
    assert labels[selector['key']] in selector['values']
    collector = policies['node-collector']
    assert collector['endpointSelector']['matchLabels'] == {
        'k8s:app': 'node-collector',
        'k8s:io.cilium.k8s.policy.serviceaccount': 'trivy-operator',
    }
    assert collector['egress'] == [
        {
            'toEntities': ['kube-apiserver'],
            'toPorts': [{'ports': [{'port': '6443', 'protocol': 'TCP'}]}],
        }
    ]


def test_checks_bundle_egress():
    path = PLATFORM / 'security/network-policies/trivy-system.yaml'
    policies = {
        obj['metadata']['name']: obj['spec'] for obj in yaml.safe_load_all(path.read_text())
    }
    bundle = policies['checks-bundle']
    assert bundle['endpointSelector'] == {
        'matchLabels': {'app.kubernetes.io/name': 'trivy-operator'}
    }
    assert JOB['template']['metadata']['labels']['app.kubernetes.io/name'] != 'trivy-operator'
    (rule,) = bundle['egress']
    assert rule['toPorts'] == [{'ports': [{'port': '443', 'protocol': 'TCP'}]}]
    if not RENDERED.is_file():
        pytest.skip('render first: uv run scripts/render-charts.py --out output/rendered')
    config = next(
        obj
        for obj in yaml.safe_load_all(RENDERED.read_text())
        if obj and obj['kind'] == 'ConfigMap' and obj['metadata']['name'] == 'trivy-operator'
    )
    registry = config['data']['policies.bundle.oci.ref'].split('/')[0]
    assert rule['toFQDNs'] == [{'matchName': registry}]


def test_only_oldest_due_report_is_replaced(job, capsys):
    new = report('b', 0, 'replacement')
    new['report']['checks'] = []
    new['report']['summary']['highCount'] = 0
    job.api.side_effect = [
        node('a'),
        report('a'),
        node('b'),
        report('b', 50),
        OPERATOR,
        CONFIG,
        {},
        report('b', 50),
        error(404),
        new,
        node('b'),
    ]
    job.refresh(['a', 'b'])
    assert deletes(job) == [
        (
            f'{job.REPORTS}/node-b',
            {
                'kind': 'DeleteOptions',
                'apiVersion': 'v1',
                'preconditions': {'uid': 'old', 'resourceVersion': '123'},
            },
        )
    ]
    output = capsys.readouterr().out
    assert 'private detail' not in output
    before, after = map(json.loads, output.splitlines())
    assert before['failed'] == ['TEST'] and before['uid'] == 'old'
    assert after['failed'] == [] and after['uid'] == 'replacement'


def test_recent_assessment_is_kept_unless_node_returned_since(job):
    job.api.side_effect = [node('a'), report('a', 2)]
    job.refresh(['a'])
    assert not deletes(job)
    job.api.side_effect = [
        node('a', 1),
        report('a', 2),
        OPERATOR,
        CONFIG,
        {},
        report('a', 0, 'new'),
        node('a', 1),
    ]
    job.refresh(['a'])
    assert len(deletes(job)) == 1


@pytest.mark.parametrize(
    'problem',
    ['owner', 'cordon', 'taint', 'hostname', 'not-ready', 'rollout', 'disabled'],
)
def test_failed_preflight_preserves_every_report(job, problem):
    second, existing = node('b'), report('b')
    operator, config = OPERATOR, CONFIG
    if problem == 'owner':
        existing['metadata']['ownerReferences'][0]['uid'] = 'previous-node'
    elif problem == 'cordon':
        second['spec']['unschedulable'] = True
    elif problem == 'taint':
        second['spec']['taints'] = [{'key': 'maintenance', 'effect': 'NoSchedule'}]
    elif problem == 'hostname':
        second['metadata']['labels']['kubernetes.io/hostname'] = 'another-node'
    elif problem == 'not-ready':
        second['status']['conditions'][0]['status'] = 'False'
    elif problem == 'rollout':
        operator = {**OPERATOR, 'metadata': {'generation': 2}}
    elif problem == 'disabled':
        config = {'data': {}}
    job.api.side_effect = [node('a'), report('a'), second, existing, operator, config]
    with pytest.raises(RuntimeError):
        job.refresh(['a', 'b'])
    assert not deletes(job)


def test_missing_report_is_awaited_instead_of_another_deletion(job, capsys):
    job.api.side_effect = [
        node('a'),
        report('a'),
        node('b'),
        error(404),
        OPERATOR,
        CONFIG,
        error(404),
        report('b', 0, 'replacement'),
        node('b'),
    ]
    job.refresh(['a', 'b'])
    assert not deletes(job)
    missing, renewed = map(json.loads, capsys.readouterr().out.splitlines())
    assert missing == {'event': 'missing', 'name': 'node-b'}
    assert renewed['event'] == 'renewed' and renewed['uid'] == 'replacement'


@pytest.mark.parametrize(
    ('problem', 'failure', 'message'),
    [
        ('timeout', TimeoutError, 'no replacement'),
        ('rollout', RuntimeError, 'rolling out'),
        ('stale', RuntimeError, 'stale'),
        ('forbidden', HTTPError, '403'),
        ('node', RuntimeError, 'node changed'),
    ],
)
def test_missing_report_without_replacement_fails_and_deletes_nothing(
    job, problem, failure, message
):
    operator, result, current = OPERATOR, report('b', 0, 'new'), node('b')
    if problem == 'timeout':
        job.time.monotonic.side_effect = [0, 1, 1801]
        result = error(404)
    elif problem == 'rollout':
        operator = {**OPERATOR, 'metadata': {'generation': 2}}
    elif problem == 'stale':
        result = report('b', 2, 'new')
    elif problem == 'forbidden':
        result = error(403)
    elif problem == 'node':
        current['metadata']['uid'] = 'reprovisioned'
    job.api.side_effect = [
        node('a'),
        report('a'),
        node('b'),
        error(404),
        operator,
        CONFIG,
        result,
        current,
    ]
    with pytest.raises(failure, match=message):
        job.refresh(['a', 'b'])
    assert not deletes(job)


@pytest.mark.parametrize(
    'override',
    [
        {'name': 'OPERATOR_ALTERNATE_REPORT_STORAGE_ENABLED', 'value': 'true'},
        {'name': 'OPERATOR_INFRA_ASSESSMENT_SCANNER_ENABLED', 'value': 'false'},
        {'name': 'OPERATOR_CONFIG_AUDIT_SCANNER_ENABLED', 'valueFrom': {}},
    ],
)
def test_operator_environment_overrides_configmap(job, override):
    operator = deepcopy(OPERATOR)
    operator['spec']['template']['spec']['containers'][0]['env'] = [override]
    job.api.side_effect = [node('a'), report('a'), operator, CONFIG]
    with pytest.raises(RuntimeError, match='collection disabled'):
        job.refresh(['a'])
    assert not deletes(job)


@pytest.mark.parametrize(
    'problem', ['conflict', 'forbidden', 'timeout', 'stale', 'scanner', 'summary', 'owner', 'node']
)
def test_one_delete_at_most_even_on_failure(job, problem):
    result = report('a', 0, 'new')
    current = node('a')
    if problem == 'timeout':
        job.time.monotonic.side_effect = [0, 1, 1801]
        result = error(404)
    elif problem == 'forbidden':
        result = error(403)
    elif problem == 'stale':
        result = report('a', 2, 'new')
    elif problem == 'scanner':
        result['report']['scanner']['version'] = ''
    elif problem == 'summary':
        result['report']['summary']['highCount'] = 0
    elif problem == 'owner':
        result['metadata']['ownerReferences'][0]['uid'] = 'other-node'
    elif problem == 'node':
        current['metadata']['uid'] = 'reprovisioned'
    job.api.side_effect = [
        node('a'),
        report('a'),
        node('b'),
        report('b', 20),
        OPERATOR,
        CONFIG,
        error(409) if problem == 'conflict' else {},
        result,
        current,
    ]
    with pytest.raises((HTTPError, RuntimeError, TimeoutError)):
        job.refresh(['a', 'b'])
    assert len(deletes(job)) == 1
