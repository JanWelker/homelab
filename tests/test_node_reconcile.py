import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / 'ansible/files/kubeadm-reconcile.sh'
COMPONENTS = ('kube-apiserver', 'kube-controller-manager', 'kube-scheduler')
INPUT = 'kubernetesVersion: RUNNING\n'


@pytest.fixture
def node(tmp_path, monkeypatch):
    manifests = tmp_path / 'manifests'
    manifests.mkdir()
    input_file = tmp_path / 'kubeadm-reconcile.yaml'
    input_file.write_text(INPUT)
    commands = tmp_path / 'bin'
    commands.mkdir()
    monkeypatch.setenv('PATH', f'{commands}:{os.environ["PATH"]}')
    monkeypatch.setenv('FIXTURE', str(tmp_path))
    for name, source in {
        'flock': 'exit 0',
        'curl': 'exit 0',
        'kubectl': 'cat "$FIXTURE/stored"',
        'kubeadm': """
if [[ $3 == control-plane ]]; then
    version=$(sed -n 's/^kubernetesVersion: //p' "$7")
    for part in kube-apiserver kube-controller-manager kube-scheduler; do
        printf '    image: registry.k8s.io/%s:%s\\n    flag: changed\\n' \\
            "$part" "$version" > "$KUBEADM_INIT_DRYRUN_DIR/$part.yaml"
    done
elif [[ $3 == upload-config ]]; then
    if [[ -e "$FIXTURE/fail-upload" ]]; then exit 1; fi
    cp "$8" "$FIXTURE/uploaded"
else
    exit 99
fi
""",
    }.items():
        command = commands / name
        command.write_text(f'#!/bin/bash\nset -eu\n{source}\n')
        command.chmod(0o755)
    return tmp_path


def set_running(node, version):
    for component in COMPONENTS:
        path = node / 'manifests' / f'{component}.yaml'
        path.write_text(f'    image: registry.k8s.io/{component}:{version}\n')
    (node / 'stored').write_text(f'kubernetesVersion: {version}\n')


def reconcile(node):
    return subprocess.run(
        ['bash', str(SCRIPT), '192.0.2.1', 'true', str(node)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_retry_after_failed_upload_uses_new_version(node):
    set_running(node, 'v1.36.1')
    fail_upload = node / 'fail-upload'
    fail_upload.touch()
    input_file = node / 'kubeadm-reconcile.yaml'
    assert reconcile(node).returncode != 0
    assert input_file.read_text() == INPUT
    assert 'flag: changed' in (node / 'manifests/kube-apiserver.yaml').read_text()
    assert not (node / 'uploaded').exists()
    assert not list(node.glob('.reconcile.*'))

    set_running(node, 'v1.37.4')
    fail_upload.unlink()
    result = reconcile(node)
    assert result.returncode == 0, result.stderr
    assert not input_file.exists()
    assert (node / 'uploaded').read_text() == 'kubernetesVersion: v1.37.4\n'
    running = [node / 'manifests' / f'{part}.yaml' for part in COMPONENTS]
    assert all('v1.37.4' in path.read_text() for path in running)
    before = [(path.stat().st_ino, path.read_bytes()) for path in running]

    input_file.write_text(INPUT)
    assert reconcile(node).returncode == 0
    assert [(path.stat().st_ino, path.read_bytes()) for path in running] == before


@pytest.mark.parametrize('bad_input', [None, 'kubernetesVersion: v1.36.1\n', INPUT * 2])
def test_reject_missing_stale_or_ambiguous_input(node, bad_input):
    set_running(node, 'v1.37.4')
    input_file = node / 'kubeadm-reconcile.yaml'
    if bad_input is None:
        input_file.unlink()
    else:
        input_file.write_text(bad_input)
    assert reconcile(node).returncode != 0
    assert 'flag:' not in (node / 'manifests/kube-apiserver.yaml').read_text()


def test_do_not_upload_over_a_different_stored_version(node):
    set_running(node, 'v1.37.4')
    (node / 'stored').write_text('kubernetesVersion: v1.37.5\n')
    result = reconcile(node)
    assert result.returncode != 0
    assert 'differs from local manifests' in result.stderr
    assert (node / 'kubeadm-reconcile.yaml').read_text() == INPUT
    assert not (node / 'uploaded').exists()
