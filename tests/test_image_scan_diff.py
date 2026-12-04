"""Tests for the parts of scripts/image-scan-diff.py that read Applications offline."""

import importlib.util
import io
import json
import pathlib
import urllib.error
from email.message import Message

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / 'scripts' / 'image-scan-diff.py'
spec = importlib.util.spec_from_file_location('image_scan_diff', SCRIPT)
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)


def test_kustomize_helm_charts_become_chart_sources(tmp_path):
    (tmp_path / 'kustomization.yaml').write_text(
        'helmCharts:\n'
        '  - name: rook-ceph\n'
        '    repo: https://charts.rook.io/release\n'
        '    version: v1.21.2\n'
        '    valuesInline:\n'
        '      a: null\n'
    )
    assert scan.kustomize_charts(tmp_path) == [
        {
            'repoURL': 'https://charts.rook.io/release',
            'chart': 'rook-ceph',
            'targetRevision': 'v1.21.2',
            'helm': {'valuesObject': {'a': None}},
        }
    ]


def test_directory_without_helm_charts_has_none(tmp_path):
    assert scan.kustomize_charts(tmp_path) == []
    (tmp_path / 'kustomization.yaml').write_text('resources:\n  - a.yaml\n')
    assert scan.kustomize_charts(tmp_path) == []


def test_reference_fills_in_docker_hub_defaults():
    assert scan.reference('redis:8-alpine') == ('registry-1.docker.io', 'library/redis', '8-alpine')
    assert scan.reference('docker.io/grafana/grafana') == (
        'registry-1.docker.io',
        'grafana/grafana',
        'latest',
    )
    assert scan.reference('ghcr.io/a/b:1@sha256:ab') == ('ghcr.io', 'a/b', 'sha256:ab')
    assert scan.reference('localhost:5000/x:2') == ('localhost:5000', 'x', '2')


def test_index_without_the_node_platform_is_a_problem():
    empty = {'manifests': []}
    attestation_only = {'manifests': [{'platform': {'os': 'unknown', 'architecture': 'unknown'}}]}
    arm = {'manifests': [{'platform': {'os': 'linux', 'architecture': 'arm64'}}]}
    good = {'manifests': [{'platform': {'os': 'linux', 'architecture': 'amd64'}}]}
    assert 'no images at all' in scan.platform_problem(empty)
    assert 'no images at all' in scan.platform_problem(attestation_only)
    assert 'linux/arm64' in scan.platform_problem(arm)
    assert scan.platform_problem(good) is None
    assert scan.platform_problem({'config': {}, 'layers': []}) is None


def test_manifest_answers_a_bearer_challenge():
    calls = []

    def opener(request, timeout):
        calls.append((request.full_url, request.get_header('Authorization')))
        if request.full_url.startswith('https://auth.example/token'):
            return io.BytesIO(json.dumps({'token': 't0k'}).encode())
        if request.get_header('Authorization') != 'Bearer t0k':
            headers = Message()
            headers['WWW-Authenticate'] = 'Bearer realm="https://auth.example/token",service="reg"'
            raise urllib.error.HTTPError(request.full_url, 401, 'no', headers, None)
        return io.BytesIO(b'{"manifests": []}')

    assert scan.manifest('reg.example/a/b:1', opener) == {'manifests': []}
    assert calls[1][0] == 'https://auth.example/token?service=reg&scope=repository%3Aa%2Fb%3Apull'
    assert calls[2] == ('https://reg.example/v2/a/b/manifests/1', 'Bearer t0k')
