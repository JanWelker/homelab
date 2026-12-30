"""Offline checks: no S3, container runtime, unseal shares or live cluster."""

import hashlib
import runpy
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/rehearse-openbao.py'
HELPER = runpy.run_path(str(SCRIPT))
KEY = 'openbao-20260101T013000Z.snap'
DATA = b'local test snapshot'
SHA = hashlib.sha256(DATA).hexdigest()


@pytest.mark.parametrize(('key', 'digest'), [('../backup', SHA), (KEY, 'short')])
def test_reject_invalid_input_before_prompt(key, digest):
    with patch('getpass.getpass') as prompt, pytest.raises(ValueError):
        HELPER['rehearse'](key, digest)
    prompt.assert_not_called()


def check_isolation(cmd, path):
    assert cmd[:2] == ['container', 'run']
    assert cmd[cmd.index('--network') + 1] == 'none'
    assert {'--rm', '-it', '--read-only'} <= set(cmd)
    assert cmd[cmd.index('--mount') + 1].startswith('type=tmpfs,target=/tmp')
    assert cmd.count('-v') == 1
    assert cmd[cmd.index('-v') + 1] == f'{path.parent}:/openbao/file:ro'
    assert list(path.parent.iterdir()) == [path]
    assert not set(cmd).intersection({'--env', '-e', '--env-file', '--publish', '-p'})
    assert cmd[-9:-7] == ['--entrypoint', '/usr/bin/timeout']
    assert cmd[-7].startswith('quay.io/openbao/openbao@sha256:')
    assert cmd[-6:-2] == ['-s', 'KILL', '900', '/bin/sh']
    assert cmd[-2:] == ['-c', HELPER['REHEARSE']]
    assert cmd[-1].index('stty -echo') < cmd[-1].index('bao operator unseal\n')


@pytest.mark.parametrize('failure', ['', 'download', 'corrupt', 'unseal', 'interrupt'])
def test_restore_only_verified_snapshot_in_isolation(failure):
    commands = []
    paths = []

    def run(cmd, **opts):
        assert all('fixture-' not in arg for arg in cmd)
        if cmd[1] == 'delete':
            assert cmd == ['container', 'delete', '--force', commands[-1]]
            assert not opts['check']
            commands.append('cleaned')
            return
        assert opts['check']
        if cmd[0] == 'aws':
            commands.append('aws')
            assert cmd[cmd.index('--endpoint-url') + 1].startswith('https://')
            assert cmd[-6:-1] == ['get-object', '--bucket', 'backup-openbao', '--key', KEY]
            env = opts['env']
            assert env['AWS_ACCESS_KEY_ID'] == 'fixture-access'
            assert env['AWS_SECRET_ACCESS_KEY'] == 'fixture-secret'
            assert 'addressing_style = path' in Path(env['AWS_CONFIG_FILE']).read_text()
            paths.append(Path(cmd[-1]))
            if failure == 'download':
                raise subprocess.CalledProcessError(1, cmd)
            paths[0].write_bytes(b'wrong' if failure == 'corrupt' else DATA)
            return
        check_isolation(cmd, paths[0])
        name = cmd[cmd.index('--name') + 1]
        commands.append(name)
        if failure == 'interrupt':
            raise KeyboardInterrupt
        if failure == 'unseal':
            raise subprocess.CalledProcessError(1, cmd)

    with (
        patch('getpass.getpass', side_effect=['fixture-access', 'fixture-secret']),
        patch('subprocess.run', side_effect=run),
    ):
        if failure:
            error = ValueError if failure == 'corrupt' else subprocess.CalledProcessError
            with pytest.raises(KeyboardInterrupt if failure == 'interrupt' else error):
                HELPER['rehearse'](KEY, SHA)
        else:
            HELPER['rehearse'](KEY, SHA)
    if failure in {'download', 'corrupt'}:
        assert commands == ['aws']
    else:
        assert commands[0] == 'aws' and commands[1].startswith('openbao-rehearsal-')
        assert commands[2:] == (['cleaned'] if failure else [])
    assert not paths[0].parent.exists()
