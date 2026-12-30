"""The migration's reading of a replica, against what kubectl really prints."""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (ROOT / 'scripts/bao-seal-migrate.sh').read_text()
POD_STATE = re.search(r'^pod_state\(\) \{\n.*?^\}\n', SCRIPT, re.M | re.S).group(0)
# kubectl exec reports a remote command's non-zero exit on stderr, after its output.
EXIT = 'command terminated with exit code {}\n'
MISMATCH = 'barrier seal type of shamir does not match loaded type of static\n'
KUBECTL = """#!/bin/sh
printf '%s' "$FAKE_OUT"
printf '%s' "$FAKE_ERR" >&2
exit "$FAKE_RC"
"""


def status(**fields):
    fields = {'initialized': True, 'sealed': False, 'type': 'shamir', **fields}
    return json.dumps(fields, indent=2) + '\n'


@pytest.mark.parametrize(
    ('stdout', 'stderr', 'code', 'expected'),
    [
        (status(is_self=True), '', 0, 'shamir active'),
        (status(type='static'), '', 0, 'static standby'),
        (status(sealed=True, migration=True), EXIT.format(2), 2, 'migrate -'),
        (status(sealed=True, type='static'), EXIT.format(2), 2, 'sealed -'),
        (status(initialized=False, sealed=True), EXIT.format(2), 2, 'down -'),
        ('', MISMATCH + EXIT.format(1), 1, 'waiting standby'),
        ('', 'error: unable to upgrade connection: container not found ("openbao")\n', 1, 'down -'),
    ],
)
def test_pod_state(tmp_path, stdout, stderr, code, expected):
    kubectl = tmp_path / 'kubectl'
    kubectl.write_text(KUBECTL)
    kubectl.chmod(0o755)
    env = {
        **os.environ,
        'PATH': f'{tmp_path}:{os.environ["PATH"]}',
        'NAMESPACE': 'openbao',
        'FAKE_OUT': stdout,
        'FAKE_ERR': stderr,
        'FAKE_RC': str(code),
    }
    result = subprocess.run(
        ['bash', '-c', POD_STATE + 'pod_state openbao-2'],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == expected
