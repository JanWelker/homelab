"""Exercise the Kured maintenance query, recording rules and local query adapter."""

import importlib.util
import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import pytest
import yaml

KURED = Path(__file__).resolve().parents[1] / 'payload/platform/kured'
GATE = yaml.safe_load((KURED / 'maintenance-gate.yaml').read_text())['data']
RULES = yaml.safe_load((KURED / 'maintenance-rules.yaml').read_text())['spec']
BLOCKER = 'gate_result{alertname="KuredMaintenanceNotReady",alertstate="firing"}'
VELERO = 'ALERTS{alertname="VeleroBackupInProgress",alertstate="firing"}'


def healthy_inputs():
    active_bao = 'namespace="openbao",service="openbao-active",job="openbao-active",instance="bao"'
    metrics = {
        'up{namespace="rook-ceph",job="rook-ceph-mgr",instance="ceph"}': 1,
        'ceph_health_status{namespace="rook-ceph",job="rook-ceph-mgr",instance="ceph"}': 0,
        f'up{{{active_bao}}}': 1,
        f'vault_core_unsealed{{{active_bao}}}': 1,
        'up{job="kube-state-metrics",instance="ksm"}': 1,
        'kube_node_status_condition{node="thor",condition="Ready",status="true"}': 1,
    }
    for node in ('odin', 'thor', 'loki'):
        target = f'namespace="kube-system",job="kube-etcd",instance="{node}",pod="etcd-{node}"'
        metrics[f'up{{{target}}}'] = 1
        metrics[f'etcd_server_has_leader{{{target}}}'] = 1
        metrics[f'etcd_server_is_leader{{{target}}}'] = int(node == 'odin')
    for pool in (1, 2):
        target = f'namespace="rook-ceph",job="rook-ceph-mgr",instance="ceph",pool_id="{pool}"'
        metrics[f'ceph_pool_metadata{{{target},name="pool-{pool}"}}'] = 1
        for state in ('total', 'active', 'clean'):
            metrics[f'ceph_pg_{state}{{{target}}}'] = 16
    for pod in range(3):
        target = f'namespace="openbao",job="kube-state-metrics",instance="ksm",pod="openbao-{pod}"'
        metrics[f'kube_pod_labels{{{target},label_openbao_sealed="false"}}'] = 1
        metrics[f'kube_pod_status_ready{{{target},condition="true"}}'] = 1
    return {series: f'{value}+0x26' for series, value in metrics.items()}


def expected_result(at, *, blocked, velero=False):
    samples = []
    if blocked:
        samples.append({'labels': BLOCKER, 'value': 1})
    if velero:
        samples.append(
            {
                'labels': VELERO.replace('ALERTS', 'gate_result'),
                'value': 1,
            }
        )
    return {'expr': 'gate_result', 'eval_time': at, 'exp_samples': samples}


def test_promql_readiness(tmp_path):
    promtool = shutil.which('promtool')
    if not promtool:
        pytest.skip('promtool is needed to evaluate the Kured readiness rules')

    inputs = healthy_inputs()
    tests = [
        (
            'healthy only after sustained recovery',
            inputs,
            [('2m30s', True), ('3m', False)],
        )
    ]
    for metric, tag, bad_values in [
        ('etcd_server_has_leader', 'pod="etcd-thor"', '1+0x6 stale 1+0x16'),
        ('etcd_server_is_leader', 'pod="etcd-odin"', '1+0x6 0 1+0x16'),
        ('ceph_pg_clean', 'pool_id="2"', '16+0x6 12 16+0x16'),
        ('ceph_pg_active', 'pool_id="2"', '16+0x6 stale 16+0x16'),
        ('kube_pod_labels', 'pod="openbao-2"', '1+0x6 stale 1+0x16'),
        ('vault_core_unsealed', 'service="openbao-active"', '1+0x6 0 1+0x16'),
        ('up', 'job="kube-state-metrics"', '1+0x6 0 1+0x16'),
    ]:
        series = next(s for s in inputs if s.startswith(metric + '{') and tag in s)
        tests.append(
            (
                f'{metric} recovers while the node stays Ready',
                {**inputs, series: bad_values},
                [('3m', False), ('3m30s', True), ('6m30s', True), ('7m', False)],
            )
        )
    for metric in ('ceph_health_status', 'ceph_pool_metadata', 'vault_core_unsealed'):
        tests.append(
            (
                f'{metric} never present',
                {s: v for s, v in inputs.items() if not s.startswith(metric + '{')},
                [('5m', True)],
            )
        )
    series = next(s for s in inputs if s.startswith('ceph_health_status{'))
    tests.append(
        (
            'scrapes stop without a stale marker',
            {**inputs, series: '0+0x6'},
            [('3m', False), ('4m30s', True)],
        )
    )

    groups = [
        *RULES['groups'],
        {
            'name': 'proxy-query',
            'interval': '30s',
            'rules': [{'record': 'gate_result', 'expr': GATE['query.promql']}],
        },
    ]
    (tmp_path / 'rules.yaml').write_text(yaml.safe_dump({'groups': groups}))
    fixtures = {
        'rule_files': ['rules.yaml'],
        'evaluation_interval': '30s',
        'group_eval_order': ['kured-maintenance', 'proxy-query'],
        'tests': [
            {
                'name': name,
                'interval': '30s',
                'input_series': [{'series': s, 'values': v} for s, v in series.items()],
                'promql_expr_test': [
                    expected_result(at, blocked=blocked) for at, blocked in checks
                ],
            }
            for name, series, checks in tests
        ],
    }
    fixtures['tests'].append(
        {
            'name': 'native firing alerts still pass through the proxy',
            'interval': '30s',
            'input_series': [
                {'series': s, 'values': v} for s, v in {**inputs, VELERO: '1+0x26'}.items()
            ],
            'promql_expr_test': [
                expected_result('2m30s', blocked=True, velero=True),
                expected_result('3m', blocked=False, velero=True),
            ],
        }
    )
    (tmp_path / 'tests.yaml').write_text(yaml.safe_dump(fixtures))
    subprocess.run([promtool, 'test', 'rules', 'tests.yaml'], cwd=tmp_path, check=True)

    # No readiness group runs; the last sample is still within Prometheus's default lookback.
    (tmp_path / 'rules.yaml').write_text(yaml.safe_dump({'groups': groups[1:]}))
    fixtures.pop('group_eval_order')
    fixtures['tests'] = [
        {
            'name': 'readiness rule evaluation stops',
            'interval': '30s',
            'input_series': [{'series': 'kured:maintenance_ready', 'values': '1 1'}],
            'promql_expr_test': [
                expected_result('1m', blocked=False),
                expected_result('1m30s', blocked=True),
            ],
        },
        {
            'name': 'readiness rules never loaded',
            'promql_expr_test': [expected_result('1m', blocked=True)],
        },
    ]
    (tmp_path / 'tests.yaml').write_text(yaml.safe_dump(fixtures))
    subprocess.run([promtool, 'test', 'rules', 'tests.yaml'], cwd=tmp_path, check=True)


def test_proxy_keeps_kured_query_contract(tmp_path):
    script = tmp_path / 'query.py'
    script.write_text(GATE['query.py'])
    (tmp_path / 'query.promql').write_text(GATE['query.promql'])
    spec = importlib.util.spec_from_file_location('maintenance_proxy', script)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)

    class Prometheus(BaseHTTPRequestHandler):
        def do_GET(self):
            if parse_qs(urlsplit(self.path).query).get('query') != [GATE['query.promql']]:
                self.send_error(400)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    result = {'status': 'success', 'data': {'resultType': 'vector', 'result': []}}
    with (
        HTTPServer(('127.0.0.1', 0), Prometheus) as prom,
        HTTPServer(('127.0.0.1', 0), gate.Handler) as proxy,
        ThreadPoolExecutor() as workers,
    ):
        workers.submit(prom.serve_forever)
        workers.submit(proxy.serve_forever)
        gate.PROMETHEUS = f'http://127.0.0.1:{prom.server_port}'
        endpoint = f'http://127.0.0.1:{proxy.server_port}/api/v1/query'
        try:
            with urlopen(endpoint, b'query=ALERTS&time=123', timeout=2) as response:
                assert json.load(response) == result
            with urlopen(endpoint + '?query=ALERTS', timeout=2) as response:
                assert json.load(response) == result
            result['warnings'] = ['partial response']
            with pytest.raises(HTTPError, match='503'):
                urlopen(endpoint, b'query=ALERTS', timeout=2)
            prom.shutdown()
            prom.server_close()
            with pytest.raises(HTTPError, match='503'):
                urlopen(endpoint, b'query=ALERTS', timeout=2)
        finally:
            proxy.shutdown()
            prom.shutdown()
