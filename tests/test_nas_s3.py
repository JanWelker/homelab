"""Exercise the NAS checks offline, without a kubeconfig or S3 credentials."""

import runpy
import subprocess
from configparser import ConfigParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / 'payload/platform'
with pytest.MonkeyPatch.context() as patch:
    patch.syspath_prepend(ROOT / 'scripts')
    CHECK = runpy.run_path(str(ROOT / 'scripts/nas-s3-check.py'))
CONFIG, *SECRETS = yaml.safe_load_all((PLATFORM / 'backup/nas-credentials.yaml').read_text())
APP = yaml.safe_load((PLATFORM / 'velero/application.yaml').read_text())
VELERO = APP['spec']['source']['helm']['valuesObject']


def test_nas_endpoint_matches_only_the_uploaders():
    endpoint = urlsplit(CONFIG['data']['S3_ENDPOINT'])
    assert endpoint.scheme == 'https'
    policies = PLATFORM / 'security/network-policies/backup.yaml'
    rules = [
        (policy['spec']['endpointSelector'], rule)
        for policy in yaml.safe_load_all(policies.read_text())
        for rule in policy['spec'].get('egress', [])
        if {'matchName': endpoint.hostname} in rule.get('toFQDNs', [])
    ]
    assert [selector for selector, _ in rules] == [
        {'matchLabels': {'k8s:app.kubernetes.io/name': 'openbao-snapshot'}},
        {'matchLabels': {'k8s:io.cilium.k8s.policy.serviceaccount': 'velero-server'}},
    ]
    for _, rule in rules:
        assert rule['toPorts'] == [{'ports': [{'port': str(endpoint.port), 'protocol': 'TCP'}]}]


def test_velero_uses_explicit_nas_profile_alongside_ceph():
    config = VELERO['configuration']
    locations = {loc['name']: loc for loc in config['backupStorageLocation']}
    ceph, nas = locations['default'], locations['nas']
    assert ceph['bucket'] == 'offsite' and ceph['prefix'] == 'backup.velero'
    assert {env['valueFrom']['secretKeyRef']['name'] for env in config['extraEnvVars']} == {
        'rook-ceph-object-user-object-store-backup.velero'
    }
    assert nas['bucket'] == 'backup-velero' and nas['prefix'] == 'velero'
    assert nas['credential'] == {'name': 'nas-velero', 'key': 'cloud'}
    assert nas['config']['s3Url'] == CONFIG['data']['S3_ENDPOINT']
    assert nas['config']['region'] == CONFIG['data']['AWS_DEFAULT_REGION']
    assert nas['config']['s3ForcePathStyle'] == 'true'
    assert 'insecureSkipTLSVerify' not in nas['config']
    [target] = [s['spec']['target'] for s in SECRETS if s['metadata']['name'] == 'nas-velero']
    profile = ConfigParser()
    profile.read_string(target['template']['data']['cloud'])
    assert dict(profile[nas['config']['profile']]) == {
        'aws_access_key_id': '{{ .AWS_ACCESS_KEY_ID }}',
        'aws_secret_access_key': '{{ .AWS_SECRET_ACCESS_KEY }}',
    }


@pytest.mark.parametrize('source', ['etcd', 'openbao', 'velero'])
def test_nas_checks_use_only_the_expected_key_and_network(source):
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

    template = CHECK['probe'](source)['spec']['template']
    pod = template['spec']
    assert pod['automountServiceAccountToken'] is False
    assert 'initContainers' not in pod
    assert pod.get('hostNetwork', False) == (source == 'etcd')
    if source == 'openbao':
        assert template['metadata']['labels']['app.kubernetes.io/name'] == 'openbao-snapshot'
    [container] = pod['containers']
    env = {v['name']: v.get('value') for v in container['env']}
    assert set(env['OTHERS'].split()) == {'backup-etcd', 'backup-openbao', 'backup-velero'} - {
        env['BUCKET']
    }
    config = {'configMapRef': {'name': CONFIG['metadata']['name']}}
    if source == 'velero':
        assert pod['serviceAccountName'] == 'velero-server'
        assert container['envFrom'] == [config]
        assert env['AWS_SHARED_CREDENTIALS_FILE'] == '/aws/cloud'
        assert [v for v in pod['volumes'] if 'emptyDir' not in v] == [
            {'name': 'aws', 'secret': {'secretName': name}}
        ]
        assert {'name': 'aws', 'mountPath': '/aws', 'readOnly': True} in container['volumeMounts']
    else:
        assert 'serviceAccountName' not in pod
        assert all('emptyDir' in volume for volume in pod['volumes'])
        assert container['envFrom'] == [config, {'secretRef': {'name': name}}]


@pytest.mark.parametrize('empty', [False, True])
@pytest.mark.parametrize(
    'failure',
    [
        '',
        'shared',
        'network',
        'corrupt',
        'delete',
        'in-use',
        'multipart',
        'list-error',
        'signer',
        'versioning',
        'generic-403',
        'lost-response',
    ],
)
def test_s3_check_fails_closed(tmp_path, failure, empty):
    # Stub only the AWS CLI. The probe still compares bytes and checks list results.
    stub = r"""
    aws() {
        shift 2
        case "$1 $2" in
            "s3api head-bucket") return 0 ;;
            "s3api list-buckets")
                if [ "$failure" = signer ]; then echo other; else echo owner; fi ;;
            "s3api get-bucket-versioning")
                if [ "$failure" = versioning ]; then echo false; else echo true; fi ;;
            "s3api list-multipart-uploads")
                if [ "$failure" = multipart ]; then echo 1; else echo 0; fi ;;
            "s3api list-objects-v2")
                if [ "$4" = backup-openbao ]; then
                    if [ "$failure" = generic-403 ]; then echo '(403)' >&2; return 1; fi
                    echo '(AccessDenied) when calling the ListObjectsV2 operation' >&2; return 1
                fi
                if [ "$4" = backup-velero ]; then
                    case "$failure" in
                        shared) return 0 ;;
                        network) return 1 ;;
                        *) echo '(AccessDenied) when calling the ListObjectsV2 operation' >&2
                           return 1 ;;
                    esac
                fi
                if [ "$6" = 1 ]; then
                    if [ "$failure" = in-use ]; then echo 1; return 0; fi
                    if [ "$failure" = list-error ]; then echo 0; return 1; fi
                fi
                if [ -e object ]; then echo 1; else echo 0; fi ;;
            "s3 cp")
                if [ "$3" = "s3://$BUCKET/preflight/$POD_UID" ]; then
                    cp object "$4"
                    if [ "$failure" = corrupt ]; then echo x >>"$4"; fi
                else
                    touch wrote
                    cp "$3" object
                    if [ "$failure" = lost-response ]; then return 1; fi
                fi ;;
            "s3 rm")
                [ "$3" = "s3://$BUCKET/preflight/$POD_UID" ] || exit 2
                [ "$failure" != delete ] && rm object ;;
            *) exit 2 ;;
        esac
    }
    """
    pod = CHECK['probe']('etcd')['spec']['template']['spec']
    program = pod['containers'][0]['command'][-1]
    result = subprocess.run(
        ['sh', '-c', stub + program.replace('/tmp/', './')],
        cwd=tmp_path,
        env={
            **CONFIG['data'],
            'AWS_ACCESS_KEY_ID': 'fixture',
            'AWS_SECRET_ACCESS_KEY': 'fixture',
            'POD_UID': 'test',
            'BUCKET': 'backup-etcd',
            'OTHERS': 'backup-openbao backup-velero',
            'REQUIRE_EMPTY': 'true' if empty else 'false',
            'EXPECTED_OWNER': 'owner',
            'failure': failure,
        },
        check=False,
    )
    initial = failure in {
        'in-use',
        'multipart',
        'list-error',
        'signer',
        'versioning',
        'generic-403',
    }
    assert (result.returncode == 0) == (not failure or (initial and not empty))
    if (empty and initial) or failure in {'shared', 'network'}:
        assert not (tmp_path / 'wrote').exists()
    assert (tmp_path / 'object').exists() == (failure == 'delete')
