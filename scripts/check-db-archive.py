"""Verify a new database claim before redirecting Barman. Run from the deployment host."""

import argparse
import json
import re
import subprocess
import time
from pathlib import Path

import yaml
from s3_probe import probe_job, uploader_template

PLATFORM = Path(__file__).resolve().parents[1] / 'payload/platform'
EXCLUDE = 'velero.io/exclude-from-backup'
CHECK = 'db-archive-check'
SECRET_METADATA = (
    r'jsonpath={.metadata.resourceVersion}{" "}'
    r'{.metadata.ownerReferences[?(@.controller==true)].uid}'
    r'{" "}{.metadata.labels.velero\.io/exclude-from-backup}'
)


def require(condition, message):
    if not condition:
        raise SystemExit(f'STOP: {message}')


def endpoint():
    routes = yaml.safe_load_all((PLATFORM / 'rook-ceph/httproute.yaml').read_text())
    [host] = next(r['spec']['hostnames'] for r in routes if r['metadata']['name'] == 'rgw-s3')
    return f'https://{host}'


def probe(namespace, region, owner, others):
    template = uploader_template('openbao-snapshot')
    job = probe_job(template, namespace, CHECK, f'{namespace}-db', others)
    job['metadata']['labels'] = {EXCLUDE: 'true'}
    template = job['spec']['template']
    # Match cnpg-backups egress without joining the real Cluster or its Services.
    template['metadata']['labels'] = {EXCLUDE: 'true', 'cnpg.io/cluster': CHECK}
    [container] = template['spec']['containers']
    container['env'].extend(
        [
            {'name': 'S3_ENDPOINT', 'value': endpoint()},
            {'name': 'AWS_DEFAULT_REGION', 'value': region},
            {'name': 'AWS_EC2_METADATA_DISABLED', 'value': 'true'},
            # RGW rejects the SDK's optional streaming checksum. The probe compares SHA-256.
            {'name': 'AWS_REQUEST_CHECKSUM_CALCULATION', 'value': 'when_required'},
            {'name': 'REQUIRE_EMPTY', 'value': 'true'},
            {'name': 'EXPECTED_OWNER', 'value': owner},
        ]
    )
    for key in ('AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY'):
        ref = {'name': 'db-archive', 'key': key}
        container['env'].append({'name': key, 'valueFrom': {'secretKeyRef': ref}})
    return job


def binding(get, namespace):
    bucket = f'{namespace}-db'
    name = f'obc-{namespace}-db-archive'
    claim = get('objectbucketclaims.objectbucket.io', 'db-archive', namespace=namespace)
    meta = claim['metadata']
    uid = meta['uid']
    require(
        claim['status']['phase'] == 'Bound'
        and not meta.get('deletionTimestamp')
        and meta.get('labels', {}).get(EXCLUDE) != 'true'
        and meta.get('annotations', {}).get('argocd.argoproj.io/sync-options')
        == 'Prune=false,Delete=false'
        and claim['spec']['storageClassName'] == 'ceph-bucket'
        and claim['spec']['bucketName'] == bucket
        and claim['spec']['objectBucketName'] == name,
        'check the database claim, retention and Velero coverage',
    )
    ob = get('objectbuckets.objectbucket.io', name)
    spec = ob['spec']
    owner = f'{name}-{uid}'
    require(
        ob['status']['phase'] == 'Bound'
        and spec['claimRef']['uid'] == uid
        and spec['reclaimPolicy'] == 'Retain'
        and spec['additionalState']['cephUser'] == owner
        and spec['endpoint']['bucketName'] == bucket,
        'check the ObjectBucket binding and owner',
    )
    cm = get('configmap', 'db-archive', namespace=namespace)
    require(
        cm['data']['BUCKET_NAME'] == bucket
        and any(r.get('controller') and r['uid'] == uid for r in cm['metadata']['ownerReferences']),
        'check the generated ConfigMap',
    )
    store = get('objectstores.barmancloud.cnpg.io', bucket, namespace=namespace)
    config = store['spec']['configuration']
    legacy = f'rook-ceph-object-user-object-store-{namespace}.db'
    creds = config.get('s3Credentials', {})
    require(
        config['destinationPath'] == f's3://offsite/{namespace}.db/'
        and config['endpointURL'] == endpoint()
        and not creds.get('inheritFromIAMRole')
        and creds.get('accessKeyId') == {'name': legacy, 'key': 'AccessKey'}
        and creds.get('secretAccessKey') == {'name': legacy, 'key': 'SecretKey'},
        'expected the original Ceph prefix, HTTPS gateway and legacy writer',
    )
    cluster = get('clusters.postgresql.cnpg.io', bucket, namespace=namespace)
    writers = [p for p in cluster['spec'].get('plugins', []) if p.get('isWALArchiver')]
    require(
        len(writers) == 1
        and writers[0]['name'] == 'barman-cloud.cloudnative-pg.io'
        and writers[0].get('enabled', True)
        and writers[0].get('parameters', {}).get('barmanObjectName') == bucket,
        'check the active WAL archiver',
    )
    return uid, owner


def check_secret(k, namespace, uid):
    # Only project metadata, including on errors. The Job checks the actual keys in-cluster.
    args = ['secret', 'db-archive', '-n', namespace, '-o', SECRET_METADATA]
    original = k('get', *args).split()
    require(len(original) == 3 and original[1:] == [uid, 'true'], 'check Secret owner and label')
    patch = [
        {'op': 'test', 'path': '/metadata/resourceVersion', 'value': original[0]},
        {'op': 'remove', 'path': '/metadata/labels/velero.io~1exclude-from-backup'},
    ]
    updated = k('patch', *args, '--dry-run=server', '--type=json', '-p', json.dumps(patch))
    require(updated.split()[-2:] == [uid, 'true'], 'admission did not restore the exclusion')
    return original


def inventory(k, bucket, owner):
    def admin(*args):
        scope = [f'--rgw-{field}=object-store' for field in ('realm', 'zonegroup', 'zone')]
        cmd = ['-n', 'rook-ceph', 'exec', 'deploy/rook-ceph-tools', '--', 'radosgw-admin']
        return json.loads(k(*cmd, 'bucket', *args, *scope, '--format=json'))

    names = admin('list')
    require(
        isinstance(names, list)
        and all(isinstance(n, str) for n in names)
        and {bucket, 'loki', 'offsite'} <= set(names),
        'unexpected RGW inventory',
    )
    stats = admin('stats', f'--bucket={bucket}')
    require(stats['owner'] == owner and stats['bucket'] == bucket, 'unexpected RGW owner')
    return sorted(
        n for n in names if n != bucket and re.fullmatch(r'loki|offsite|[a-z0-9-]+-db', n)
    )


def run_probe(k, namespace, region, owner, others):
    require(
        not k(
            '-n',
            namespace,
            'get',
            'clusters.postgresql.cnpg.io',
            CHECK,
            '--ignore-not-found',
            '-o',
            'name',
        ),
        'probe label overlaps a database',
    )
    job = probe(namespace, region, owner, others)
    identity = 'jsonpath={.metadata.name}{" "}{.metadata.uid}'
    name, uid = k('-n', namespace, 'create', '-f', '-', '-o', identity, body=job).split()
    print(
        f'{namespace}/{name}: testing empty bucket and {len(others)} cross-bucket denials',
        flush=True,
    )
    deadline = time.monotonic() + job['spec']['activeDeadlineSeconds'] + 30
    while time.monotonic() < deadline:
        current = json.loads(k('-n', namespace, 'get', 'job.batch', name, '-o', 'json'))
        require(current['metadata']['uid'] == uid, 'probe Job was replaced')
        status = current.get('status', {})
        conditions = {c['type'] for c in status.get('conditions', []) if c['status'] == 'True'}
        require(
            not status.get('failed') and not conditions & {'Failed', 'FailureTarget'},
            f'{name} failed; inspect the Job before retrying',
        )
        if 'Complete' in conditions and status.get('succeeded') == 1:
            return
        time.sleep(3)
    raise SystemExit(f'STOP: {name} timed out')


def check(k, namespace, transfer):
    def get(kind, name, *, namespace=None):
        scope = ['-n', namespace] if namespace else []
        return json.loads(k(*scope, 'get', kind, name, '-o', 'json'))

    uid, owner = binding(get, namespace)
    secret = check_secret(k, namespace, uid)
    others = inventory(k, f'{namespace}-db', owner)
    print(f'{namespace}: binding, RGW owner and Velero exclusion on read and dry-run update OK')
    if transfer:
        region = get('storageclass', 'ceph-bucket')['parameters']['region']
        run_probe(k, namespace, region, owner, others)
        require(binding(get, namespace) == (uid, owner), 'binding changed during the test')
        require(check_secret(k, namespace, uid) == secret, 'Secret changed during the test')
        print(f'{namespace}: RGW identity, empty bucket and cross-bucket list denials OK')
        print(f'{namespace}: multipart SHA-256 round trip and cleanup OK')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('namespace')
    parser.add_argument('--context', required=True, help='expected current kubectl context')
    parser.add_argument('--probe', action='store_true', help='create a disposable S3 test Job')
    args = parser.parse_args()
    valid = re.fullmatch(r'[a-z0-9]([a-z0-9-]{0,58}[a-z0-9])?', args.namespace)
    require(valid, 'invalid database namespace')
    current = subprocess.check_output(['kubectl', 'config', 'current-context'], text=True).strip()
    require(current == args.context, 'check the current kubectl context')

    def k(*cmd, body=None):
        result = subprocess.run(
            ['kubectl', '--context', args.context, *cmd],
            input=json.dumps(body) if body else None,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
        require(result.returncode == 0, f'kubectl {" ".join(cmd[:3])} failed')
        return result.stdout.strip()

    check(k, args.namespace, args.probe)


if __name__ == '__main__':
    main()
