import gzip
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'verify-backup-generation.py'
WINDOW = '2026-01-01T01:00:00Z'
SNAPSHOT = '2026-01-01T05:00:00Z'
DB_BASE = 'authentik.db/authentik/base/20260101T030000'
FIRST_WAL = 'authentik.db/authentik/wals/0000000100000000/000000010000000000000FFF.gz'
LAST_WAL = 'authentik.db/authentik/wals/0000000100000001/000000010000000100000000.gz'
ETCD = 'backup.etcd/etcd-20260101T010500Z.db'


def put(root, key, content):
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def archive(root, key, members):
    path = root / key
    path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(path, 'w:gz') as tar:
        for name, data in members.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))


def velero(root, schedule, namespace, *, phase='Completed'):
    name = f'{schedule}-20260101020000'
    base = f'backup.velero/backups/{name}'
    uid = f'{schedule}-uid'
    backup = {
        'metadata': {'name': name, 'uid': uid, 'labels': {'velero.io/schedule-name': schedule}},
        'status': {
            'phase': 'Completed',
            'startTimestamp': '2026-01-01T02:00:00Z',
            'completionTimestamp': '2026-01-01T02:40:00Z',
        },
    }
    put(root, f'{base}/velero-backup.json', json.dumps(backup).encode())
    pvc = {
        'metadata': {
            'namespace': namespace,
            'name': 'data',
            'annotations': {'velero.io/data-upload-name': 'backup/upload-data'},
        },
    }
    upload = {
        'metadata': {
            'name': 'upload-data',
            'namespace': 'backup',
            'labels': {'velero.io/backup-uid': uid},
        },
        'spec': {'sourceNamespace': namespace, 'sourcePVC': 'data', 'snapshotType': 'CSI'},
        'status': {
            'phase': phase,
            'snapshotID': 'id',
            'completionTimestamp': '2026-01-01T02:39:00Z',
        },
    }
    archive(
        root,
        f'{base}/{name}.tar.gz',
        {
            f'resources/persistentvolumeclaims/namespaces/{namespace}/data.json': json.dumps(
                pvc
            ).encode(),
            'resources/datauploads.velero.io/namespaces/backup/upload-data.json': json.dumps(
                upload
            ).encode(),
        },
    )
    put(root, f'{base}/{name}-itemoperations.json.gz', gzip.compress(b'[]'))
    put(root, f'backup.velero/kopia/{namespace}/kopia.repository', b'format')
    put(root, f'backup.velero/kopia/{namespace}/q12/pack', b'unique encrypted data')
    return name


def job(name, hour):
    return {
        'metadata': {
            'name': f'{name}-123',
            'namespace': 'backup',
            'ownerReferences': [{'kind': 'CronJob', 'name': name}],
        },
        'status': {
            'conditions': [{'type': 'Complete', 'status': 'True'}],
            'startTime': f'2026-01-01T01:{hour}0:00Z',
            'completionTime': f'2026-01-01T01:{hour}9:00Z',
        },
    }


def bao(root, key, *, corruption=False):
    meta, state = b'{"Size":5}', b'state'
    hashes = f'{hashlib.sha256(meta).hexdigest()}  meta.json\n'
    hashes += f'{hashlib.sha256(state).hexdigest()}  state.bin\n'
    archive(
        root,
        key,
        {
            'meta.json': meta,
            'state.bin': b'wrong' if corruption else state,
            'SHA256SUMS': hashes.encode(),
            'SHA256SUMS.sealed': b'encrypted',
        },
    )


def list_source(source, destination):
    destination.write_text(
        json.dumps(
            {
                path.relative_to(source).as_posix(): path.stat().st_size
                for path in source.rglob('*')
                if path.is_file()
            }
        )
    )


@pytest.fixture
def captured(tmp_path):
    source = tmp_path / 'source'
    daily = velero(source, 'velero-daily', 'authentik')
    sessions = velero(source, 'velero-sessions', 'claude-dev')
    put(
        source,
        f'{DB_BASE}/backup.info',
        b'status=DONE\n'
        b'tablespaces=None\n'
        b'begin_time=2026-01-01 03:00:00+00:00\n'
        b'end_time=2026-01-01 03:25:00+00:00\n'
        b'begin_wal=000000010000000000000FFF\n'
        b'end_wal=000000010000000100000000\n'
        b'xlog_segment_size=1048576\n',
    )
    archive(source, f'{DB_BASE}/data.tar.gz', {'PG_VERSION': b'18', 'backup_label': b'base'})
    for key in (FIRST_WAL, LAST_WAL):
        put(source, key, gzip.compress(bytes(1024 * 1024)))

    page = b'data' * 128
    put(source, ETCD, page + hashlib.sha256(page).digest())
    bao_key = 'backup.openbao/openbao-20260101T013500Z.snap'
    bao(source, bao_key)
    evidence = {
        'version': 1,
        'window_start': WINDOW,
        'velero_prefix': 'backup.velero',
        'velero': {'velero-daily': daily, 'velero-sessions': sessions},
        'expected_pvcs': {
            'velero-daily': ['authentik/data'],
            'velero-sessions': ['claude-dev/data'],
        },
        'expected_databases': ['authentik/authentik'],
        'databases': {
            'authentik/authentik': {
                'id': '20260101T030000',
                'server_path': 'authentik.db/authentik',
            },
        },
        'snapshots': {
            'etcd': {'key': ETCD, 'job': job('etcd-backup', 0)},
            'openbao': {'key': bao_key, 'job': job('openbao-snapshot', 3)},
        },
    }
    keys = tmp_path / 'inventory.json'
    list_source(source, keys)
    return source, keys, evidence


def run(*args):
    return subprocess.run(
        [sys.executable, SCRIPT, *args], capture_output=True, text=True, check=False
    )


def record(source, keys, evidence):
    path = keys.with_name('evidence.json')
    path.write_text(json.dumps(evidence))
    return run('record', '--inventory', keys, '--evidence', path, source)


def verify(nas, manifest, *, snapshot=SNAPSHOT, not_before=WINDOW):
    return run(
        'verify',
        '--manifest',
        manifest,
        '--snapshot-time',
        snapshot,
        '--not-before',
        not_before,
        nas,
    )


def assert_rejected(result, message):
    assert result.returncode == 1
    assert result.stdout == ''
    assert message in result.stderr


@pytest.fixture
def copied(tmp_path, captured):
    source, keys, evidence = captured
    recorded = record(source, keys, evidence)
    assert recorded.returncode == 0, recorded.stderr
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(recorded.stdout)
    nas = shutil.copytree(source, tmp_path / 'nas')
    return nas, manifest


def test_verified_timestamp_and_freshness(copied):
    nas, manifest = copied
    result = verify(nas, manifest)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f'{WINDOW}\n'
    assert result.stderr == ''
    assert_rejected(verify(nas, manifest, not_before='2026-01-01T01:01:00Z'), 'stale')


def test_delayed_source_run_outlasts_nas_snapshot(copied):
    nas, manifest = copied
    # Same verified objects, but a NAS snapshot before either Velero run finished.
    assert_rejected(
        verify(nas, manifest, snapshot='2026-01-01T02:25:00Z'), 'snapshot predates completion'
    )


@pytest.mark.parametrize(
    ('key', 'remove', 'message'),
    [
        (LAST_WAL, True, 'missing'),
        ('backup.velero/kopia/authentik/q12/pack', False, 'SHA-256 mismatch'),
    ],
)
def test_missing_object_and_interrupted_transfer(copied, key, remove, message):
    nas, manifest = copied
    path = nas / key
    if remove:
        path.unlink()
    else:
        path.write_bytes(path.read_bytes()[:5])
    assert_rejected(verify(nas, manifest), message)


def test_source_capture_missing_listed_object(captured):
    source, keys, evidence = captured
    (source / FIRST_WAL).unlink()
    assert_rejected(record(source, keys, evidence), 'object inventory differs')


def test_source_listing_cannot_hide_gap_in_wal(captured):
    source, keys, evidence = captured
    (source / FIRST_WAL).unlink()
    objects = json.loads(keys.read_text())
    del objects[FIRST_WAL]
    keys.write_text(json.dumps(objects))
    assert_rejected(record(source, keys, evidence), 'missing or empty object')


def test_incomplete_source_download(captured):
    source, keys, evidence = captured
    put(source, 'backup.velero/kopia/authentik/q12/pack', b'partial')
    assert_rejected(record(source, keys, evidence), 'source size mismatch')


def test_same_size_corruption(copied):
    nas, manifest = copied
    path = nas / 'backup.velero/kopia/authentik/q12/pack'
    data = path.read_bytes()
    path.write_bytes(b'x' + data[1:])
    assert_rejected(verify(nas, manifest), 'SHA-256 mismatch')


def test_incomplete_dataupload_and_missing_pvc(captured):
    source, keys, evidence = captured
    evidence['expected_pvcs']['velero-daily'].append('authentik/other-pvc')
    assert_rejected(record(source, keys, evidence), 'PVCs differ')
    evidence['expected_pvcs']['velero-daily'].pop()
    velero(source, 'velero-daily', 'authentik', phase='InProgress')
    list_source(source, keys)
    assert_rejected(record(source, keys, evidence), 'incomplete DataUpload')


def test_missing_database(captured):
    source, keys, evidence = captured
    evidence['expected_databases'].append('umami/umami')
    assert_rejected(record(source, keys, evidence), 'database coverage differs')


@pytest.mark.parametrize('kind', ['etcd', 'openbao'])
def test_source_snapshot_checksum_rejects_corrupt_file(captured, kind):
    source, keys, evidence = captured
    key = evidence['snapshots'][kind]['key']
    if kind == 'etcd':
        data = (source / key).read_bytes()
        put(source, key, b'x' + data[1:])
    else:
        bao(source, key, corruption=True)
    list_source(source, keys)
    assert_rejected(
        record(source, keys, evidence),
        'checksum mismatch' if kind == 'etcd' else 'SHA256SUMS mismatch',
    )


def test_does_not_follow_symlink(copied, tmp_path):
    nas, manifest = copied
    path = nas / ETCD
    other = path.rename(tmp_path / 'outside')
    path.symlink_to(other)
    assert_rejected(verify(nas, manifest), 'not a regular file')
