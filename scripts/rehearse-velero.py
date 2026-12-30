"""Exercise Velero's NAS location with a random file and two empty scratch namespaces."""

import argparse
import json
import re
import subprocess
import time
import uuid
from pathlib import Path

import yaml

PLATFORM = Path(__file__).resolve().parents[1] / 'payload/platform'
SOURCE = 'velero-nas-check'
TARGET = 'velero-nas-restore'
LABEL = 'homelab.wlkr.ch/velero-rehearsal'
CONTEXT = None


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
            return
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


def rehearse():
    for name, bucket in [('default', 'offsite'), ('nas', 'backup-velero')]:
        loc = get('backup', f'backupstoragelocations.velero.io/{name}')
        if (
            loc['spec']['objectStorage']['bucket'] != bucket
            or loc['status']['phase'] != 'Available'
        ):
            raise SystemExit(f'Check location {name} before starting')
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


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--context', required=True, help='expected kubectl context')
    args = parser.parse_args()
    CONTEXT = args.context
    if (
        subprocess.check_output(['kubectl', 'config', 'current-context'], text=True).strip()
        != CONTEXT
    ):
        parser.error('Check the current kubectl context')
    rehearse()
