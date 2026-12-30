"""Exercise the NAS checks offline, without a kubeconfig or S3 credentials."""

import runpy
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / 'payload/platform'
CHECK = runpy.run_path(str(ROOT / 'scripts/nas-s3-check.py'))
CONFIG, *SECRETS = yaml.safe_load_all((PLATFORM / 'backup/nas-credentials.yaml').read_text())


def test_nas_endpoint_matches_only_the_snapshot_uploader():
    endpoint = urlsplit(CONFIG['data']['S3_ENDPOINT'])
    assert endpoint.scheme == 'https'
    policies = PLATFORM / 'security/network-policies/backup.yaml'
    [(selector, rule)] = [
        (policy['spec']['endpointSelector'], rule)
        for policy in yaml.safe_load_all(policies.read_text())
        for rule in policy['spec'].get('egress', [])
        if {'matchName': endpoint.hostname} in rule.get('toFQDNs', [])
    ]
    assert selector == {'matchLabels': {'k8s:app.kubernetes.io/name': 'openbao-snapshot'}}
    assert rule['toPorts'] == [{'ports': [{'port': str(endpoint.port), 'protocol': 'TCP'}]}]


@pytest.mark.parametrize(
    ('source', 'other', 'cronjob'),
    [('etcd', 'openbao', 'etcd-backup'), ('openbao', 'etcd', 'openbao-snapshot')],
)
def test_nas_checks_use_only_the_expected_key_and_network(source, other, cronjob):
    name = f'nas-{source}'
    [secret] = [s['spec'] for s in SECRETS if s['metadata']['name'] == name]
    assert secret['target']['name'] == name
    labels = secret['target']['template']['metadata']['labels']
    assert labels['velero.io/exclude-from-backup'] == 'true'
    assert {item['remoteRef']['key'] for item in secret['data']} == {f'backup/{name}'}
    assert {item['secretKey']: item['remoteRef']['property'] for item in secret['data']} == {
        'AWS_ACCESS_KEY_ID': 'access-key-id',
        'AWS_SECRET_ACCESS_KEY': 'secret-access-key',
    }
    policy = (ROOT / 'scripts/lib/bao-platform.hcl').read_text()
    assert f'path "kv/data/backup/{name}" {{\n  capabilities = ["read"]\n}}' in policy
    assert 'backup/*' not in policy

    template = CHECK['probe'](source, other, cronjob)['spec']['template']
    pod = template['spec']
    assert pod['automountServiceAccountToken'] is False
    assert 'initContainers' not in pod and 'serviceAccountName' not in pod
    assert all('emptyDir' in volume for volume in pod['volumes'])
    assert pod.get('hostNetwork', False) == (source == 'etcd')
    if source == 'openbao':
        assert template['metadata']['labels']['app.kubernetes.io/name'] == cronjob
    [container] = pod['containers']
    assert container['envFrom'] == [
        {'configMapRef': {'name': CONFIG['metadata']['name']}},
        {'secretRef': {'name': name}},
    ]


@pytest.mark.parametrize('failure', ['', 'shared', 'network', 'corrupt', 'delete'])
def test_nas_check_fails_closed(tmp_path, failure):
    # Stub only the AWS CLI. The probe still compares bytes and checks list results.
    stub = r"""
    aws() {
        shift 2
        case "$1 $2" in
            "s3api head-bucket") return 0 ;;
            "s3api list-objects-v2")
                if [ "$4" = "$OTHER" ]; then
                    case "$failure" in
                        shared) return 0 ;;
                        network) return 1 ;;
                        *) echo '(AccessDenied)' >&2; return 1 ;;
                    esac
                fi
                if [ -e object ]; then echo 1; else echo 0; fi ;;
            "s3 cp")
                if [ "$3" = "s3://$BUCKET/preflight/$POD_UID" ]; then
                    cp object "$4"
                    if [ "$failure" = corrupt ]; then echo x >>"$4"; fi
                else
                    cp "$3" object
                fi ;;
            "s3 rm")
                [ "$3" = "s3://$BUCKET/preflight/$POD_UID" ] || exit 2
                [ "$failure" != delete ] && rm object ;;
            *) exit 2 ;;
        esac
    }
    """
    result = subprocess.run(
        ['sh', '-c', stub + CHECK['PROBE'].replace('/tmp/', './')],
        cwd=tmp_path,
        env={
            **CONFIG['data'],
            'AWS_ACCESS_KEY_ID': 'fixture',
            'AWS_SECRET_ACCESS_KEY': 'fixture',
            'POD_UID': 'test',
            'BUCKET': 'backup-etcd',
            'OTHER': 'backup-openbao',
            'failure': failure,
        },
        check=False,
    )
    assert (result.returncode == 0) == (not failure)
    assert (tmp_path / 'object').exists() == (failure == 'delete')
