"""Run the deployed snapshot uploader with a local stand-in for the AWS CLI."""

import hashlib
import subprocess
from pathlib import Path

import pytest
import yaml

BACKUP = Path(__file__).resolve().parents[1] / 'payload/platform/backup'
SCRIPT = yaml.safe_load((BACKUP / 'nas-upload.yaml').read_text())['data']['upload.sh']
STUB = r"""
date() { echo 20261230T010000Z; }
aws() {
    [ "$1" = --endpoint-url ] && [ "$2" = "$S3_ENDPOINT" ] || exit 3
    shift 2
    case "$1 $2" in
        "s3 cp")
            [ "$3" = "./$source.$ext" ] && [ "$4" = "s3://backup-$source/$newest" ] || exit 4
            if [ "$failure" = upload ]; then return 1; fi ;;
        "s3api head-object")
            [ "$4" = "backup-$source" ] && [ "$6" = "$newest" ] || exit 5
            if [ "$failure" = size ]; then echo 0; else echo 3; fi ;;
        "s3api list-objects-v2")
            [ "$4" = "backup-$source" ] || exit 6
            [ "$5" = "--encoding-type" ] && [ "$6" = url ] || exit 8
            cat fixture
            if [ "$failure" = partial ]; then return 1; fi ;;
        "s3 rm")
            echo "$3" >> removed
            if [ "$failure" = delete ]; then return 1; fi ;;
        *) exit 7 ;;
    esac
}
"""


@pytest.mark.parametrize('source', ['etcd', 'openbao'])
@pytest.mark.parametrize(
    ('count', 'failure'),
    [(1, ''), (14, ''), (15, ''), (19, ''), (0, 'empty')]
    + [(19, f) for f in ('upload', 'size', 'partial', 'missing', 'delete')],
)
def test_snapshot_retention(tmp_path, source, count, failure):
    ext, name = ('db', 'etcd-backup') if source == 'etcd' else ('snap', 'openbao-snapshot')
    docs = yaml.safe_load_all((BACKUP / f'{name}.yaml').read_text())
    cron = next(obj for obj in docs if obj['kind'] == 'CronJob')
    pod = cron['spec']['jobTemplate']['spec']['template']['spec']
    [upload] = pod['containers']
    assert upload['command'] == ['/bin/sh', '/uploader/upload.sh', source]
    assert upload['envFrom'] == [
        {'configMapRef': {'name': 'nas-s3'}},
        {'secretRef': {'name': f'nas-{source}'}},
    ]
    assert all('envFrom' not in c for c in pod['initContainers'])

    newest = f'{source}-20261230T010000Z.{ext}'
    old = [f'{source}-202612{day:02}T010000Z.{ext}' for day in range(1, count)]
    entries = [*reversed(old), f'{source}-manual.{ext}', f'other/{newest}', 'preflight/data']
    entries.append(f'manual%0A{source}-20261130T010000Z.{ext}%0Aother')
    if count and failure != 'missing':
        entries += [newest, newest]
    (tmp_path / 'fixture').write_text('\n'.join(entries) + '\n')
    snapshot = tmp_path / f'{source}.{ext}'
    snapshot.write_bytes(b'abc')
    script = SCRIPT.replace('/tmp/', './').replace('/snapshot/', './')
    result = subprocess.run(
        ['sh', '-c', STUB + script, 'upload.sh', source],
        cwd=tmp_path,
        env={
            'AWS_ACCESS_KEY_ID': 'fixture',
            'AWS_SECRET_ACCESS_KEY': 'fixture',
            'S3_ENDPOINT': 'https://nas.example',
            'source': source,
            'ext': ext,
            'newest': newest,
            'failure': failure,
        },
        check=False,
        capture_output=True,
    )
    assert (result.returncode == 0) == (not failure)
    if not failure:
        digest = hashlib.sha256(snapshot.read_bytes()).hexdigest()
        assert result.stdout.split()[0].decode() == digest
    removed = tmp_path / 'removed'
    expected = old[: max(0, count - 14)]
    if failure:
        expected = old[:1] if failure == 'delete' else []
    assert (removed.read_text().splitlines() if removed.exists() else []) == [
        f's3://backup-{source}/{key}' for key in expected
    ]
