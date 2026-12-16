"""Kubeadm pins the public key, not the certificate or the PEM encoding."""

import base64
import hashlib
import pathlib
import subprocess
import sys

import yaml

SCRIPT = pathlib.Path(__file__).parents[1] / 'scripts/join-trust.py'


def test_bootstrap_and_existing_cluster(tmp_path):
    config = tmp_path / 'kubeconfig'
    command = [sys.executable, str(SCRIPT), str(config), '192.0.2.1']
    assert (
        subprocess.check_output(command).strip() == b'--discovery-token-unsafe-skip-ca-verification'
    )
    key = tmp_path / 'key'
    cert = subprocess.check_output(
        [
            'openssl',
            'req',
            '-x509',
            '-newkey',
            'rsa:2048',
            '-nodes',
            '-subj',
            '/CN=test',
            '-keyout',
            str(key),
        ]
    )
    der = subprocess.check_output(
        ['openssl', 'pkey', '-in', str(key), '-pubout', '-outform', 'DER']
    )
    cluster = {
        'server': 'https://192.0.2.1:6443',
        'certificate-authority-data': base64.b64encode(cert).decode(),
    }
    config.write_text(yaml.safe_dump({'clusters': [{'cluster': cluster}]}))
    expected = '--discovery-token-ca-cert-hash=sha256:' + hashlib.sha256(der).hexdigest()
    assert subprocess.check_output(command, text=True).strip() == expected
    assert subprocess.run([*command[:-1], '192.0.2.2'], check=False).returncode != 0
    config.write_text('clusters: [broken')
    result = subprocess.run(command, check=False, capture_output=True)
    assert result.returncode != 0 and not result.stdout and b'broken' not in result.stderr
