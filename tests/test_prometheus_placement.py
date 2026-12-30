import importlib.util
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/prometheus-placement.py'
spec = importlib.util.spec_from_file_location('prometheus_placement', SCRIPT)
placement = importlib.util.module_from_spec(spec)
spec.loader.exec_module(placement)


def container(name, cpu, memory, *, sidecar=False):
    return {'name': name, 'requests': {'cpu': cpu, 'memory': memory}, 'sidecar': sidecar}


def pod(node='', **overrides):
    return {
        'node': node,
        'target': False,
        'phase': 'Running',
        'fixed': [],
        'review': [],
        'init': [],
        'containers': [],
        'observed': [],
        'overhead': {},
        'requests': {},
        'allocated': {},
        'actuated': {},
        'selector': {},
        'tolerations': [],
        **overrides,
    }


def test_pod_requests_include_reloader_init_sidecars_overhead_and_resize():
    target = pod(
        containers=[container('prometheus', '1e-1', '2Gi'), container('reloader', '20m', '32Mi')],
        init=[
            container('sidecar', '50m', '128Mi', sidecar=True),
            container('init', '200m', '64Mi'),
        ],
        overhead={'cpu': '5m', 'memory': '16Mi'},
        observed=[{'name': 'prometheus', 'allocated': {'cpu': '320m', 'memory': '3Gi'}}],
    )
    assert placement.pod_requests(target).display() == '255m/2224.0Mi'
    assert placement.pod_requests(target, resident=True).display() == '395m/3248.0Mi'
    target.update(requests={'memory': '4Gi'}, allocated={'memory': '5Gi'})
    assert placement.pod_requests(target).display() == '255m/4112.0Mi'
    assert placement.pod_requests(target, resident=True).display() == '395m/5120.0Mi'


def test_loss_matrix_keeps_fixed_reservations_and_does_not_double_count_prometheus():
    def node(name, **overrides):
        return {
            'name': name,
            'ready': True,
            'cordoned': False,
            'taints': [],
            'labels': {'disk': 'ssd'},
            'allocatable': {'cpu': '2', 'memory': '4Gi', 'pods': '2'},
            **overrides,
        }

    target = pod(
        'freya',
        target=True,
        containers=[container('prometheus', '1', '3Gi')],
        selector={'disk': 'ssd'},
        review=['volume topology/attachment'],
    )
    osd = pod('tyr', fixed=['OSD'], containers=[container('ceph', '500m', '1Gi')])
    movable = pod('tyr', containers=[container('app', '400m', '512Mi')])
    finished = pod('freya', phase='Succeeded', containers=[container('job', '1', '2Gi')])
    snapshot = {
        'nodes': [
            node('freya'),
            node('tyr'),
            node('odin'),
            node(
                'loki',
                ready=False,
                cordoned=True,
                labels={},
                taints=[{'key': 'dedicated', 'value': 'ceph', 'effect': 'NoSchedule'}],
            ),
        ],
        'pods': [target, osd, movable, finished],
    }
    result = placement.report(snapshot, {'freya', 'tyr', 'loki', 'baldur'})
    assert 'Missing inventory workers: baldur' in result
    assert 'odin' not in result
    assert 'Lose tyr: other displaced requests 400m/512.0Mi' in result
    baseline, loses_freya = result.split('\nLose freya:', maxsplit=1)
    assert 'freya (stays): 1000m/1024.0Mi current' in baseline
    alternate = 'tyr (moves): 100m/-512.0Mi current / 500m/0.0Mi immovable-only'
    assert alternate in baseline
    assert alternate in loses_freya.split('\nLose ', maxsplit=1)[0]
    assert 'no pod slot' in result
    assert 'NotReady, cordoned, nodeSelector, NoSchedule:dedicated' in result
    assert 'Review on moves: volume topology/attachment' in result


@pytest.mark.skipif(not shutil.which('kubectl'), reason='needs kubectl for its output projection')
def test_kubectl_projection_omits_non_scheduling_fields(tmp_path, monkeypatch):
    node = {
        'metadata': {'name': 'freya'},
        'status': {
            'allocatable': {'cpu': '2', 'memory': '4Gi', 'pods': '100'},
            'conditions': [{'type': 'Ready', 'status': 'True'}],
        },
    }
    target = {
        'metadata': {
            'namespace': 'monitoring',
            'name': 'prom-0',
            'labels': {
                'operator.prometheus.io/name': 'kube-prometheus-stack-prometheus',
            },
        },
        'spec': {
            'nodeName': 'freya',
            'containers': [
                {
                    'name': 'prometheus',
                    'env': [{'name': 'TOKEN', 'value': 'env-must-not-be-collected'}],
                    'resources': {'requests': {'cpu': '200m', 'memory': '2Gi'}},
                }
            ],
        },
        'status': {'phase': 'Running'},
    }
    other = {'metadata': {'namespace': 'monitoring', 'name': 'other'}, 'spec': {'containers': []}}
    responses = {
        '/api': {'apiVersion': 'v1', 'kind': 'APIVersions', 'versions': ['v1']},
        '/apis': {'apiVersion': 'v1', 'kind': 'APIGroupList', 'groups': []},
        '/api/v1': {
            'kind': 'APIResourceList',
            'groupVersion': 'v1',
            'resources': [
                {'name': 'nodes', 'kind': 'Node', 'namespaced': False, 'verbs': ['get', 'list']},
                {'name': 'pods', 'kind': 'Pod', 'namespaced': True, 'verbs': ['get', 'list']},
            ],
        },
        '/api/v1/nodes': {'apiVersion': 'v1', 'kind': 'NodeList', 'items': [node]},
        '/api/v1/pods': {'apiVersion': 'v1', 'kind': 'PodList', 'items': [target, other]},
    }

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            body = responses.get(urlsplit(self.path).path)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    with HTTPServer(('127.0.0.1', 0), Api) as server, ThreadPoolExecutor() as worker:
        config = tmp_path / 'kubeconfig'
        config.write_text(
            yaml.safe_dump(
                {
                    'apiVersion': 'v1',
                    'kind': 'Config',
                    'clusters': [
                        {
                            'name': 'mock',
                            'cluster': {'server': f'http://127.0.0.1:{server.server_port}'},
                        }
                    ],
                    'contexts': [{'name': 'mock', 'context': {'cluster': 'mock'}}],
                }
            )
        )
        monkeypatch.setenv('KUBECONFIG', str(config))
        monkeypatch.setenv('HOME', str(tmp_path))
        worker.submit(server.serve_forever)
        try:
            snapshot = placement.collect('mock')
        finally:
            server.shutdown()
    assert 'env-must-not-be-collected' not in json.dumps(snapshot)
    assert 'Prometheus: freya; full request 200m/2048.0Mi' in placement.report(snapshot, {'freya'})
