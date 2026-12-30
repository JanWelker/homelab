#!/usr/bin/env python3
"""Record source evidence and verify an immutable NAS backup generation offline."""

import argparse
import datetime as dt
import gzip
import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path, PurePosixPath

CHUNK = 1024 * 1024


def require(condition, message):
    if not condition:
        raise ValueError(message)


def timestamp(value):
    result = dt.datetime.fromisoformat(value)
    require(result.utcoffset() is not None, f'timezone missing from {value!r}')
    return result.astimezone(dt.UTC)


def path_key(value):
    path = PurePosixPath(value)
    require(
        path.parts
        and not path.is_absolute()
        and '..' not in path.parts
        and path.as_posix() == value
        and not any(c in value for c in '\r\n\\\x00'),
        f'invalid object key: {value!r}',
    )
    return value


def component(value):
    require(re.fullmatch(r'[a-z0-9][a-z0-9.-]*', value), f'invalid name: {value!r}')
    return value


def inventory(root):
    """The immutable tree must contain only ordinary object files and directories."""
    require(root.is_dir() and not root.is_symlink(), 'capture must be a directory')
    files = {}
    for directory, subdirs, names in root.walk(on_error=raise_walk_error):
        for name in subdirs:
            require(not (directory / name).is_symlink(), f'symlink in capture: {name}')
        for name in names:
            path = directory / name
            key = path_key(path.relative_to(root).as_posix())
            require(path.is_file() and not path.is_symlink(), f'not a regular file: {key}')
            with path.open('rb') as stream:
                files[key] = [
                    path.stat().st_size,
                    hashlib.file_digest(stream, 'sha256').hexdigest(),
                ]
    return files


def raise_walk_error(error):
    raise error


def compare_keys(expected, actual):
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)
    require(
        not missing and not extra,
        f'object inventory differs: missing {missing[:5]}, extra {extra[:5]}',
    )


def unique_entries(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f'duplicate JSON key: {key}')
        result[key] = value
    return result


def tar_members(path):
    # Stream through to the gzip trailer; never extract archive paths.
    with gzip.open(path, 'rb') as raw, tarfile.open(fileobj=raw, mode='r|') as archive:
        for member in archive:
            yield member, archive.extractfile(member) if member.isfile() else None
        while raw.read(CHUNK):
            pass


def velero_uploads(path):
    """Get the DataUploads the archived PVCs will actually use on restore."""
    claims, uploads = {}, {}
    any_resource = False
    for member, stream in tar_members(path):
        if stream is None:
            continue
        parts = PurePosixPath(member.name).parts
        any_resource |= bool(parts and parts[0] == 'resources')
        if len(parts) != 5 or parts[0] != 'resources' or parts[2] != 'namespaces':
            continue
        group, namespace, filename = parts[1], parts[3], parts[4]
        if group not in {'persistentvolumeclaims', 'datauploads.velero.io'}:
            continue
        obj = json.load(stream)
        metadata = obj['metadata']
        name = metadata['name']
        key = f'{namespace}/{name}'
        require(
            filename == f'{name}.json' and metadata['namespace'] == namespace,
            f'{member.name}: archive and object identity differ',
        )
        if group == 'datauploads.velero.io':
            require(key not in uploads, f'duplicate archived DataUpload: {key}')
            uploads[key] = obj
        else:
            ref = metadata.get('annotations', {}).get('velero.io/data-upload-name')
            if ref is not None:
                require(key not in claims, f'duplicate archived PVC: {key}')
                claims[key] = ref
    require(any_resource, f'empty Velero resource archive: {path.name}')
    return {pvc: uploads[ref] for pvc, ref in claims.items()}


class Generation:
    def __init__(self, root, files, evidence, cutoff):
        self.root = root
        self.files = files
        self.evidence = evidence
        self.window = timestamp(evidence['window_start']), cutoff

    def artifact(self, key):
        key = path_key(key)
        require(key in self.files and self.files[key][0] > 0, f'missing or empty object: {key}')
        return self.root / key

    def run_time(self, name, start, finish):
        earliest, latest = self.window
        started, completed = timestamp(start), timestamp(finish)
        require(
            earliest <= started <= completed <= latest,
            f'{name}: run outside generation window or snapshot predates completion',
        )
        return started

    def check(self):
        evidence = self.evidence
        require(evidence['version'] == 1, 'unsupported evidence version')
        schedules = ('velero-daily', 'velero-sessions')
        require(set(evidence['velero']) == set(schedules), 'both Velero schedules are required')
        require(
            set(evidence['expected_pvcs']) == set(schedules), 'expected PVCs required per schedule'
        )
        expected = evidence['expected_databases']
        require(
            expected
            and len(set(expected)) == len(expected)
            and set(expected) == set(evidence['databases']),
            'database coverage differs from expected inventory',
        )
        paths = {db['server_path'] for db in evidence['databases'].values()}
        require(len(paths) == len(expected), 'duplicate Barman server path')
        require(set(evidence['snapshots']) == {'etcd', 'openbao'}, 'both snapshots are required')
        times = [self.velero(schedule) for schedule in schedules]
        times.extend(self.database(name, db) for name, db in evidence['databases'].items())
        times.extend(self.snapshot(kind, entry) for kind, entry in evidence['snapshots'].items())
        return min(times)

    def velero(self, schedule):
        prefix = path_key(self.evidence['velero_prefix'])
        name = component(self.evidence['velero'][schedule])
        base = f'{prefix}/backups/{name}'
        backup = json.loads(self.artifact(f'{base}/velero-backup.json').read_bytes())
        metadata, status = backup['metadata'], backup['status']
        require(
            metadata['name'] == name
            and metadata['labels']['velero.io/schedule-name'] == schedule
            and status['phase'] == 'Completed'
            and not status.get('errors'),
            f'{name}: backup identity or completion mismatch',
        )
        started = self.run_time(name, status['startTimestamp'], status['completionTimestamp'])
        expected = self.evidence['expected_pvcs'][schedule]
        require(schedule != 'velero-daily' or expected, f'{name}: expected daily PVC list is empty')
        require(len(set(expected)) == len(expected), f'{name}: duplicate expected PVC')
        uploads = velero_uploads(self.artifact(f'{base}/{name}.tar.gz'))
        require(
            uploads.keys() == set(expected), f'{name}: DataUpload PVCs differ from expected list'
        )
        for pvc, upload in uploads.items():
            spec, uploaded = upload['spec'], upload['status']
            ns = component(spec['sourceNamespace'])
            require(
                pvc == f'{ns}/{component(spec["sourcePVC"])}'
                and upload['metadata']['labels']['velero.io/backup-uid'] == metadata['uid']
                and spec['snapshotType'] == 'CSI'
                and uploaded['phase'] == 'Completed'
                and uploaded['snapshotID'],
                f'{name}: invalid or incomplete DataUpload for {pvc}',
            )
            require(
                started
                <= timestamp(uploaded['completionTimestamp'])
                <= timestamp(status['completionTimestamp']),
                f'{name}: DataUpload for {pvc} completed outside the backup run',
            )
        for ns in {pvc.split('/')[0] for pvc in uploads}:
            repo = f'{prefix}/kopia/{ns}/'
            self.artifact(f'{repo}kopia.repository')
            require(
                any(size and key.startswith(f'{repo}q') for key, (size, _) in self.files.items()),
                f'{repo}: no Kopia metadata pack',
            )
        if uploads:
            self.artifact(f'{base}/{name}-itemoperations.json.gz')
        return started

    def database(self, name, entry):
        server = path_key(entry['server_path'])
        backup_id = entry['id']
        require(re.fullmatch(r'\d{8}T\d{6}', backup_id), f'{name}: invalid Barman backup ID')
        base = f'{server}/base/{backup_id}'
        info = dict(
            line.split('=', 1)
            for line in self.artifact(f'{base}/backup.info').read_text().splitlines()
        )
        # This deployment uses full Barman Cloud backups without user tablespaces.
        require(
            info['status'] == 'DONE' and info.get('tablespaces', 'None') == 'None',
            f'{name}: expected a completed base backup without tablespaces',
        )
        started = self.run_time(name, info['begin_time'], info['end_time'])
        check_base(self, base)
        size = int(info['xlog_segment_size'])
        require(
            2**20 <= size <= 2**30 and size.bit_count() == 1, f'{name}: invalid WAL segment size'
        )
        wals = wal_range(info['begin_wal'], info['end_wal'], size, len(self.files))
        timeline = info['begin_wal'][:8]
        if timeline != '00000001':
            history = f'{server}/wals/{timeline}.history'
            self.artifact(history if history in self.files else f'{history}.gz')
        for wal in wals:
            key = f'{server}/wals/{wal[:16]}/{wal}.gz'
            with gzip.open(self.artifact(key), 'rb') as stream:
                total = 0
                while chunk := stream.read(CHUNK):
                    total += len(chunk)
                    require(total <= size, f'{key}: oversized WAL segment')
                require(total == size, f'{key}: truncated WAL segment')
        return started

    def snapshot(self, kind, entry):
        job = entry['job']
        spec = job['metadata']
        status = job['status']
        cron = {'etcd': 'etcd-backup', 'openbao': 'openbao-snapshot'}[kind]
        require(
            spec['namespace'] == 'backup'
            and any(
                ref['kind'] == 'CronJob' and ref['name'] == cron for ref in spec['ownerReferences']
            )
            and any(
                c['type'] == 'Complete' and c['status'] == 'True' for c in status['conditions']
            ),
            f'{cron}: expected a completed Job owned by the CronJob',
        )
        started = self.run_time(spec['name'], status['startTime'], status['completionTime'])
        key = entry['key']
        suffix = {'etcd': 'db', 'openbao': 'snap'}[kind]
        match = re.fullmatch(rf'{kind}-(\d{{8}}T\d{{6}}Z)\.{suffix}', PurePosixPath(key).name)
        require(match, f'{cron}: unexpected snapshot filename')
        uploaded = dt.datetime.strptime(match[1], '%Y%m%dT%H%M%SZ').replace(tzinfo=dt.UTC)
        require(
            started <= uploaded <= timestamp(status['completionTime']),
            f'{cron}: snapshot filename outside its Job run',
        )
        path = self.artifact(key)
        if kind == 'etcd':
            check_etcd(path, self.files[key][0])
        else:
            check_openbao(path)
        return started


def check_base(generation, base):
    # Barman numbers additional pieces of a split data tarball from 0001.
    generation.artifact(f'{base}/data.tar.gz')
    parts = sorted(
        key
        for key in generation.files
        if re.fullmatch(rf'{re.escape(base)}/data(?:_\d{{4,}})?\.tar\.gz', key)
    )
    expected = {'PG_VERSION', 'backup_label'}
    for index, key in enumerate(parts):
        suffix = f'_{index:04d}' if index else ''
        require(key == f'{base}/data{suffix}.tar.gz', f'{base}: missing base backup part')
        for member, stream in tar_members(generation.artifact(key)):
            if stream is not None and member.size > 0:
                expected.discard(PurePosixPath(member.name).as_posix())
    require(not expected, f'{base}: missing base backup members: {sorted(expected)}')


def wal_range(first, last, size, inventory_size):
    per_log = 2**32 // size
    numbers = []
    for wal in (first, last):
        require(re.fullmatch(r'[0-9A-F]{24}', wal), f'invalid WAL segment: {wal!r}')
        segment = int(wal[16:], 16)
        require(segment < per_log, f'WAL segment exceeds log boundary: {wal}')
        numbers.append(int(wal[8:16], 16) * per_log + segment)
    begin, end = numbers
    require(
        first[:8] == last[:8] and 0 <= end - begin < inventory_size,
        'unsupported cross-timeline, reversed or incomplete WAL range',
    )
    return (f'{first[:8]}{n // per_log:08X}{n % per_log:08X}' for n in range(begin, end + 1))


def check_etcd(path, size):
    # etcdctl snapshot save appends a SHA-256 digest to the bbolt database.
    require(size > 32 and (size - 32) % 512 == 0, 'etcd snapshot has no checksum trailer')
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        remaining = size - 32
        while remaining:
            chunk = stream.read(min(remaining, CHUNK))
            require(chunk, 'truncated etcd snapshot')
            digest.update(chunk)
            remaining -= len(chunk)
        require(stream.read() == digest.digest(), 'etcd snapshot checksum mismatch')


def check_openbao(path):
    required = {'meta.json', 'state.bin', 'SHA256SUMS', 'SHA256SUMS.sealed'}
    hashes = {}
    sums = {}
    for member, stream in tar_members(path):
        name = member.name
        require(
            name in required - hashes.keys() and stream is not None and member.size > 0,
            f'unexpected, duplicate or empty OpenBao member: {name}',
        )
        if name == 'SHA256SUMS':
            require(member.size <= 4096, 'invalid OpenBao SHA256SUMS size')
            lines = stream.read().decode('ascii').splitlines()
            sums = dict(line.split('  ', 1)[::-1] for line in lines)
            require(len(lines) == len(sums) == 2, 'invalid OpenBao SHA256SUMS')
        digest = hashlib.sha256()
        while chunk := stream.read(CHUNK):
            digest.update(chunk)
        hashes[name] = digest.hexdigest()
    require(
        hashes.keys() == required and sums == {k: hashes[k] for k in ('meta.json', 'state.bin')},
        'OpenBao SHA256SUMS mismatch or missing snapshot member',
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    record = commands.add_parser('record', help='emit a manifest from a frozen source capture')
    record.add_argument(
        '--inventory', required=True, type=Path, help='source object keys and sizes'
    )
    record.add_argument('--evidence', required=True, type=Path)
    verify = commands.add_parser('verify', help='emit one UTC recovery timestamp on success')
    verify.add_argument('--manifest', required=True, type=Path)
    verify.add_argument(
        '--snapshot-time', required=True, help='creation time of mounted NAS snapshot'
    )
    verify.add_argument('--not-before', required=True, help='oldest acceptable source timestamp')
    for command in (record, verify):
        command.add_argument('capture', type=Path, help='root of immutable backup objects')
    args = parser.parse_args()

    try:
        now = dt.datetime.now(dt.UTC)
        files = inventory(args.capture)
        if args.command == 'record':
            source = json.loads(args.inventory.read_bytes(), object_pairs_hook=unique_entries)
            compare_keys(source.keys(), files.keys())
            for key, size in source.items():
                require(type(size) is int and size == files[key][0], f'source size mismatch: {key}')
            evidence = json.loads(args.evidence.read_bytes(), object_pairs_hook=unique_entries)
            Generation(args.capture, files, evidence, now).check()
            print(json.dumps({'evidence': evidence, 'files': files}, sort_keys=True))
        else:
            manifest = json.loads(args.manifest.read_bytes(), object_pairs_hook=unique_entries)
            evidence, source = manifest['evidence'], manifest['files']
            cutoff = timestamp(args.snapshot_time)
            require(cutoff <= now, 'NAS snapshot is in the future')
            compare_keys(source.keys(), files.keys())
            for key, recorded in source.items():
                require(recorded == files[key], f'size or SHA-256 mismatch: {key}')
            oldest = Generation(args.capture, files, evidence, cutoff).check()
            require(oldest >= timestamp(args.not_before), 'backup generation is stale')
            print(oldest.isoformat(timespec='seconds').replace('+00:00', 'Z'))
    except (
        OSError,
        EOFError,
        tarfile.TarError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
    ) as error:
        print(f'backup generation: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
