"""Rehearse a Velero NAS restore with a random file or an isolated database copy."""

import argparse
import json
import re
import subprocess
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import yaml

PLATFORM = Path(__file__).resolve().parents[1] / 'payload/platform'
SOURCE = 'velero-nas-check'
TARGET = 'velero-nas-restore'
LABEL = 'homelab.wlkr.ch/velero-rehearsal'
CONTEXT = None
DATABASES = {'umami': {'primary'}, 'advent-wollbi': {'primary', 'replica'}}
EXCLUDE = {'velero.io/exclude-from-backup': 'true'}


def kubectl(*args, obj=None):
    if not CONTEXT:
        raise SystemExit('Specify the kubectl context')
    return subprocess.run(
        ['kubectl', '--context', CONTEXT, *args],
        input=json.dumps(obj) if obj else None,
        stdout=subprocess.PIPE,
        text=True,
        check=True,
    ).stdout.strip()


def get(namespace, resource, *args):
    return json.loads(kubectl('-n', namespace, 'get', resource, *args, '-o', 'json'))


def create(namespace, kind, name, spec, version='v1'):
    obj = {
        'apiVersion': version,
        'kind': kind,
        'metadata': {'namespace': namespace, 'name': name},
        'spec': spec,
    }
    if namespace.startswith('nas-pg-'):
        obj['metadata']['labels'] = EXCLUDE
    print(kubectl('create', '-f', '-', obj=obj), flush=True)


def scratch(namespace, run):
    # Refuse an existing namespace, including one left by an interrupted test.
    labels = {LABEL: run, 'pod-security.kubernetes.io/enforce': 'restricted'}
    obj = {
        'apiVersion': 'v1',
        'kind': 'Namespace',
        'metadata': {'name': namespace, 'labels': labels},
    }
    print(kubectl('create', '-f', '-', obj=obj), flush=True)
    create(
        namespace,
        'CiliumNetworkPolicy',
        'isolated',
        {
            'endpointSelector': {},
            'ingressDeny': [{'fromEntities': ['all']}],
            'egressDeny': [{'toEntities': ['all']}],
        },
        'cilium.io/v2',
    )


def wait(namespace, resource, phase='Completed'):
    deadline = time.monotonic() + 600
    last = None
    while time.monotonic() < deadline:
        status = get(namespace, resource).get('status', {})
        current = status.get('phase')
        if current != last:
            print(f'{resource}: {current}', flush=True)
            last = current
        if current == phase and not status.get('errors'):
            if status.get('warnings'):
                print(f'{resource}: review {status["warnings"]} warning(s)', flush=True)
            return status
        if current in {'Failed', 'PartiallyFailed', 'FailedValidation', 'Completed'}:
            raise SystemExit(f'{resource} failed; inspect its status before cleanup')
        time.sleep(4)
    raise SystemExit(f'Timed out waiting for {resource}; inspect before cleanup')


def file_digest(namespace):
    # Borrow the existing BusyBox pin without inheriting the DaemonSet's privileges.
    docs = yaml.safe_load_all((PLATFORM / 'kube-vip/daemonset.yaml').read_text())
    ds = next(d for d in docs if d['kind'] == 'DaemonSet')
    init = ds['spec']['template']['spec']['initContainers']
    image = next(c['image'] for c in init if c['name'] == 'adopt')
    writing = namespace == SOURCE
    command = 'sha256sum /data/sample'
    if writing:
        command = 'dd if=/dev/urandom of=/data/sample bs=1048576 count=16 2>/dev/null; ' + command
    pod = {
        'restartPolicy': 'Never',
        'automountServiceAccountToken': False,
        'securityContext': {
            'runAsNonRoot': True,
            'runAsUser': 1000,
            'fsGroup': 1000,
            'seccompProfile': {'type': 'RuntimeDefault'},
        },
        'containers': [
            {
                'name': 'check',
                'image': image,
                'command': ['sh', '-ec', command],
                'securityContext': {
                    'readOnlyRootFilesystem': True,
                    'allowPrivilegeEscalation': False,
                    'capabilities': {'drop': ['ALL']},
                },
                'volumeMounts': [{'name': 'data', 'mountPath': '/data', 'readOnly': not writing}],
            }
        ],
        'volumes': [{'name': 'data', 'persistentVolumeClaim': {'claimName': 'probe'}}],
    }
    create(namespace, 'Pod', 'check', pod)
    wait(namespace, 'pod/check', 'Succeeded')
    digest = kubectl('-n', namespace, 'logs', 'check').split()[0]
    if not re.fullmatch('[0-9a-f]{64}', digest):
        raise SystemExit('Expected a SHA-256 digest')
    print(namespace, digest, flush=True)
    return digest


def transfer(kind, run):
    upload = kind == 'datauploads'
    label = 'backup' if upload else 'restore'
    items = get('backup', f'{kind}.velero.io', '-l', f'velero.io/{label}-name={run}')['items']
    if len(items) != 1 or items[0]['status']['phase'] != 'Completed':
        raise SystemExit(f'Expected one completed {kind} transfer')
    spec = items[0]['spec']
    if spec['backupStorageLocation'] != 'nas' or spec['sourceNamespace'] != SOURCE:
        raise SystemExit('Unexpected transfer source')
    if upload:
        if spec['sourcePVC'] != 'probe':
            raise SystemExit('Unexpected source PVC')
        return items[0]['status']['snapshotID']
    target = spec['targetVolume']
    if target['namespace'] != TARGET or target['pvc'] != 'probe':
        raise SystemExit('Unexpected restore destination')
    return spec['snapshotID']


def check_location(name, bucket):
    loc = get('backup', f'backupstoragelocations.velero.io/{name}')
    if loc['spec']['objectStorage']['bucket'] != bucket or loc['status']['phase'] != 'Available':
        raise SystemExit(f'Check location {name} before starting')


def rehearse():
    check_location('default', 'offsite')
    check_location('nas', 'backup-velero')
    run = 'nas-check-' + uuid.uuid4().hex[:12]
    print(f'Run: {run}. Only remove scratch namespaces labelled {LABEL}={run}.', flush=True)
    for ns in [SOURCE, TARGET]:
        scratch(ns, run)
    create(
        SOURCE,
        'PersistentVolumeClaim',
        'probe',
        {
            'storageClassName': 'rook-ceph-block',
            'accessModes': ['ReadWriteOnce'],
            'resources': {'requests': {'storage': '1Gi'}},
        },
    )
    expected = file_digest(SOURCE)
    scope = {
        'includedNamespaces': [SOURCE],
        'excludedResources': [
            'pods',
            'secrets',
            'serviceaccounts',
            'configmaps',
            'events',
            'events.events.k8s.io',
            'ciliumnetworkpolicies.cilium.io',
            'configauditreports.aquasecurity.github.io',
        ],
    }
    create(
        'backup',
        'Backup',
        run,
        {**scope, 'storageLocation': 'nas', 'snapshotMoveData': True, 'ttl': '24h'},
        'velero.io/v1',
    )
    wait('backup', f'backups.velero.io/{run}')
    snapshot = transfer('datauploads', run)
    if not snapshot:
        raise SystemExit('No uploaded snapshot')
    create(
        'backup',
        'Restore',
        run,
        {**scope, 'backupName': run, 'namespaceMapping': {SOURCE: TARGET}, 'restorePVs': True},
        'velero.io/v1',
    )
    wait('backup', f'restores.velero.io/{run}')
    if transfer('datadownloads', run) != snapshot:
        raise SystemExit('Unexpected download snapshot')
    if file_digest(TARGET) != expected:
        raise SystemExit('Restored file differs')
    print('Velero NAS restore OK: one upload, one download, matching SHA-256')
    print(f'Check the run labels before cleanup: kubectl get ns {SOURCE} {TARGET} -L {LABEL}')


def database_uploads(source, backup):
    obj = get('backup', f'backups.velero.io/{backup}')
    spec, status = obj['spec'], obj['status']
    if 'backup' not in spec.get('excludedNamespaces', []):
        raise SystemExit('Select a daily backup with "backup" in excludedNamespaces')
    if (
        obj['metadata']['labels'].get('velero.io/schedule-name') != 'velero-daily'
        or status['phase'] != 'Completed'
        or status.get('errors')
        or status.get('warnings')
        or status.get('backupItemOperationsFailed')
        or datetime.fromisoformat(status['expiration']) <= datetime.now(UTC)
        or spec.get('storageLocation') != 'nas'
        or spec.get('snapshotMoveData') is not True
    ):
        raise SystemExit('Expected a completed, unexpired NAS daily backup with volume data')
    items = get('backup', 'datauploads.velero.io', '-l', f'velero.io/backup-name={backup}')
    snapshots = {}
    for item in items['items']:
        spec, status = item['spec'], item['status']
        claim = spec['sourcePVC']
        if spec['sourceNamespace'] != source or not re.fullmatch(rf'{source}-db-\d+', claim):
            continue
        if (
            claim in snapshots
            or spec['backupStorageLocation'] != 'nas'
            or status['phase'] != 'Completed'
            or not status.get('snapshotID')
        ):
            raise SystemExit('Unexpected or incomplete database upload')
        snapshots[claim] = status['snapshotID']
    if len(snapshots) != len(DATABASES[source]):
        raise SystemExit('Missing or unexpected database uploads; check the backup inventory')
    return snapshots


def database_modifier(run):
    # Exclude copies at restore time, including after an interrupted rehearsal.
    # Kubernetes collects this namespaced ConfigMap with its cluster-scoped owner.
    uid = kubectl('get', 'namespace', run, '-o', 'jsonpath={.metadata.uid}')
    rule = {
        'conditions': {'groupResource': 'persistentvolumeclaims'},
        'mergePatches': [{'patchData': json.dumps({'metadata': {'labels': EXCLUDE}})}],
    }
    obj = {
        'apiVersion': 'v1',
        'kind': 'ConfigMap',
        'metadata': {
            'namespace': 'backup',
            'name': run,
            'labels': {LABEL: run, **EXCLUDE},
            'ownerReferences': [{'apiVersion': 'v1', 'kind': 'Namespace', 'name': run, 'uid': uid}],
        },
        'immutable': True,
        'data': {'rules.yaml': yaml.safe_dump({'version': 'v1', 'resourceModifierRules': [rule]})},
    }
    print(kubectl('create', '-f', '-', obj=obj), flush=True)


def database_restore(source, backup, target):
    return {
        'backupName': backup,
        'includedNamespaces': [source],
        'namespaceMapping': {source: target},
        'includedResources': ['persistentvolumeclaims'],
        'includeClusterResources': False,
        'restorePVs': True,
        'resourceModifier': {'kind': 'ConfigMap', 'name': target},
        'labelSelector': {
            'matchLabels': {'cnpg.io/cluster': f'{source}-db', 'cnpg.io/pvcRole': 'PG_DATA'}
        },
    }


def verify_downloads(source, run, uploads):
    items = get('backup', 'datadownloads.velero.io', '-l', f'velero.io/restore-name={run}')
    remaining = uploads.copy()
    for item in items['items']:
        spec, status = item['spec'], item['status']
        target = spec['targetVolume']
        if (
            spec['sourceNamespace'] != source
            or spec['backupStorageLocation'] != 'nas'
            or target['namespace'] != run
            or status['phase'] != 'Completed'
            or status.get('progress', {}).get('bytesDone', 0) <= 0
            or remaining.pop(target['pvc'], None) != spec['snapshotID']
        ):
            raise SystemExit('Wrong or incomplete database download')
    if remaining:
        raise SystemExit('Missing database download')


def bound_volumes():
    # An available PV could bind before we can check what the mover wrote.
    volumes = json.loads(kubectl('get', 'pv', '-o', 'json'))['items']
    if not volumes or any(
        item['spec'].get('storageClassName') == 'rook-ceph-block'
        and (item['status']['phase'] != 'Bound' or not item['spec'].get('claimRef'))
        for item in volumes
    ):
        raise SystemExit('Check for unbound Ceph volumes before starting')
    return {item['metadata']['name'] for item in volumes}


def restored_claims(source, run, uploads, existing):
    roles = {}
    used = set(existing)
    for item in get(run, 'pvc')['items']:
        name = item['metadata']['name']
        labels = item['metadata'].get('labels', {})
        role = labels.get('cnpg.io/instanceRole')
        volume = item['spec'].get('volumeName')
        if (
            name not in uploads
            or labels.get('velero.io/restore-name') != run
            or labels.get('velero.io/exclude-from-backup') != 'true'
            or labels.get('cnpg.io/cluster') != f'{source}-db'
            or labels.get('cnpg.io/pvcRole') != 'PG_DATA'
            or role in roles
            or not volume
            or volume in used
            or item['status']['phase'] != 'Bound'
            or item['spec']['storageClassName'] != 'rook-ceph-block'
        ):
            raise SystemExit('Expected fresh, bound, restored database claims only')
        roles[role] = name
        used.add(volume)
    if roles.keys() != DATABASES[source] or set(roles.values()) != uploads.keys():
        raise SystemExit('Missing or unexpected database roles')
    return roles


def standby_volume(run):
    existing = bound_volumes()
    create(
        run,
        'PersistentVolumeClaim',
        'rebuilt',
        {
            'storageClassName': 'rook-ceph-block',
            'accessModes': ['ReadWriteOnce'],
            'resources': {'requests': {'storage': '2Gi'}},
        },
    )
    wait(run, 'pvc/rebuilt', 'Bound')
    volume = get(run, 'pvc/rebuilt')['spec'].get('volumeName')
    if not volume or volume in existing:
        raise SystemExit('Expected a new volume for the rebuilt standby')


def database_pod(source, claims):
    # Same digest-pinned PostgreSQL build as the platform. Reject other majors in the pod.
    docs = yaml.safe_load_all((PLATFORM / 'authentik/database.yaml').read_text())
    image = next(d['spec']['imageName'] for d in docs if d['kind'] == 'Cluster')
    if not re.fullmatch(r'ghcr\.io/cloudnative-pg/postgresql:[^@]+@sha256:[0-9a-f]{64}', image):
        raise SystemExit('Check the PostgreSQL image pin')
    check = Path(__file__).with_name('lib') / 'rehearse-postgres.sh'
    return {
        'restartPolicy': 'Never',
        'activeDeadlineSeconds': 540,
        'automountServiceAccountToken': False,
        'enableServiceLinks': False,
        'securityContext': {
            'runAsNonRoot': True,
            'runAsUser': 26,
            'runAsGroup': 26,
            'fsGroup': 26,
            'seccompProfile': {'type': 'RuntimeDefault'},
        },
        'containers': [
            {
                'name': 'check',
                'image': image,
                'workingDir': '/scratch',
                'command': ['/bin/sh', '-c', check.read_text(), 'check', source],
                'securityContext': {
                    'readOnlyRootFilesystem': True,
                    'allowPrivilegeEscalation': False,
                    'capabilities': {'drop': ['ALL']},
                },
                'resources': {
                    'requests': {'cpu': '100m', 'memory': '512Mi'},
                    'limits': {'memory': '1Gi'},
                },
                'volumeMounts': [
                    {'name': name, 'mountPath': f'/scratch/{name}'} for name in [*claims, 'work']
                ],
            }
        ],
        'volumes': [
            {'name': name, 'persistentVolumeClaim': {'claimName': pvc}}
            for name, pvc in claims.items()
        ]
        + [{'name': 'work', 'emptyDir': {'medium': 'Memory', 'sizeLimit': '64Mi'}}],
    }


def rehearse_database(source, backup):
    if source not in DATABASES or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}', backup):
        raise SystemExit('Check the database and backup names')
    check_location('nas', 'backup-velero')
    uploads = database_uploads(source, backup)
    run = f'nas-pg-{source}-{uuid.uuid4().hex[:10]}'
    print(f'Run: {run}. Only remove the scratch namespace labelled {LABEL}={run}.', flush=True)
    scratch(run, run)
    kubectl('-n', run, 'wait', '--for=condition=Valid', 'ciliumnetworkpolicy/isolated')
    database_modifier(run)
    existing = bound_volumes()
    create('backup', 'Restore', run, database_restore(source, backup, run), 'velero.io/v1')
    status = wait('backup', f'restores.velero.io/{run}')
    if status.get('warnings'):
        raise SystemExit('Review the restore warnings before starting PostgreSQL')
    verify_downloads(source, run, uploads)
    claims = restored_claims(source, run, uploads, existing)
    print(f'{len(claims)} NAS downloads matched; all volumes are new', flush=True)
    if 'replica' in claims:
        standby_volume(run)
        claims['rebuilt'] = 'rebuilt'
    create(run, 'Pod', 'check', database_pod(source, claims))
    wait(run, 'pod/check', 'Succeeded')
    if not kubectl('-n', run, 'logs', 'check').endswith('PostgreSQL scratch recovery OK'):
        raise SystemExit('Missing PostgreSQL verification result')
    print(f'{source}: PostgreSQL scratch recovery OK')
    print(f'Check the run label before cleanup: kubectl get namespace {run} -L {LABEL}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context', required=True, help='expected kubectl context')
    parser.add_argument('--database', choices=DATABASES, help='restore real database PVCs')
    parser.add_argument('--backup', help='completed NAS daily backup for --database')
    args = parser.parse_args()
    if bool(args.database) != bool(args.backup):
        parser.error('Specify --database and --backup together')
    CONTEXT = args.context
    if (
        subprocess.check_output(['kubectl', 'config', 'current-context'], text=True).strip()
        != CONTEXT
    ):
        parser.error('Check the current kubectl context')
    if args.database:
        rehearse_database(args.database, args.backup)
    else:
        rehearse()
