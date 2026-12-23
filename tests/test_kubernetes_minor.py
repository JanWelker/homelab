import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ANSIBLE = Path(__file__).resolve().parents[1] / 'ansible'
TARGET = 'v1.37.4'
OLD = 'v1.36.8'
IMAGE = f'kubernetes-{TARGET}-x86-64.raw'


def executable(path, content):
    path.write_text(content)
    path.chmod(0o755)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def artifacts(tmp_path, monkeypatch):
    release = tmp_path / 'release'
    release.mkdir()
    (release / IMAGE).write_bytes(b'new sysext')
    executable(
        release / 'kubeadm',
        f"""#!/bin/bash
if [[ $1 == version ]]; then echo {TARGET}; exit 0; fi
if [[ -e "$FIXTURE/fail-upgrade" ]]; then exit 1; fi
printf '%s\\n' "$*" >> "$FIXTURE/upgrade-log"
""",
    )
    (release / 'kubeadm.sha256').write_text(digest(release / 'kubeadm'))

    commands = tmp_path / 'bin'
    commands.mkdir()
    executable(commands / 'flock', '#!/bin/sh\nexit 0\n')
    executable(commands / 'uname', '#!/bin/sh\necho x86_64\n')
    if sys.platform == 'darwin':
        executable(commands / 'sha256sum', '#!/bin/sh\nexec /usr/bin/shasum -a 256 "$@"\n')
    executable(
        commands / 'curl',
        """#!/bin/sh
while [ "$#" -gt 3 ]; do shift; done
cp "$FIXTURE/release/${1##*/}" "$3"
""",
    )
    (tmp_path / 'extensions').mkdir()
    (tmp_path / 'extensions/old.raw').write_bytes(b'old sysext')
    (tmp_path / 'kubernetes.raw').symlink_to(tmp_path / 'extensions/old.raw')
    monkeypatch.setenv('PATH', f'{commands}:{os.environ["PATH"]}')
    monkeypatch.setenv('FIXTURE', str(tmp_path))
    monkeypatch.setenv('KUBERNETES_STATE_DIR', str(tmp_path / 'staged'))
    monkeypatch.setenv('KUBERNETES_CONFIG_DIR', str(tmp_path))
    monkeypatch.setenv('KUBERNETES_EXTENSION_DIR', str(tmp_path / 'extensions'))
    return tmp_path


def minor(action, sha, *args):
    return subprocess.run(
        ['bash', str(ANSIBLE / 'files/kubernetes-minor.sh'), action, TARGET, sha, *args],
        text=True,
        capture_output=True,
        check=False,
    )


def test_bad_artifact_does_not_replace_current_extension(artifacts):
    assert minor('stage', '1' * 64).returncode != 0
    assert not (artifacts / 'staged' / TARGET / IMAGE).exists()
    sha = digest(artifacts / 'release' / IMAGE)
    (artifacts / 'release' / IMAGE).unlink()
    assert minor('stage', sha).returncode != 0
    assert (artifacts / 'kubernetes.raw').read_bytes() == b'old sysext'


def test_interrupted_upgrade_must_be_retried_before_activation(artifacts):
    sha = digest(artifacts / 'release' / IMAGE)
    assert minor('stage', sha).returncode == 0
    assert 'already staged' in minor('stage', sha).stdout
    assert minor('prepare-activation', sha).returncode != 0
    staged = artifacts / 'staged' / TARGET
    (artifacts / 'fail-upgrade').touch()
    assert minor('upgrade', sha, 'apply', TARGET).returncode != 0
    assert (staged / 'upgrade-pending').exists()
    assert minor('prepare-activation', sha).returncode != 0
    (artifacts / 'fail-upgrade').unlink()
    assert minor('upgrade', sha, 'apply', TARGET).returncode == 0
    assert not (staged / 'upgrade-pending').exists()
    assert 'already upgraded' in minor('upgrade', sha, 'apply', TARGET).stdout
    assert (artifacts / 'upgrade-log').read_text() == f'upgrade apply {TARGET}\n'
    assert minor('prepare-activation', sha).returncode == 0
    assert (artifacts / 'extensions' / IMAGE).samefile(staged / IMAGE)
    assert (artifacts / 'kubernetes.raw').read_bytes() == b'old sysext'


def test_staging_rechecks_existing_artifacts(artifacts):
    sha = digest(artifacts / 'release' / IMAGE)
    assert minor('stage', sha).returncode == 0
    staged_image = artifacts / 'staged' / TARGET / IMAGE
    staged_image.write_bytes(b'tampered')
    assert minor('upgrade', sha, 'node').returncode != 0
    assert not (artifacts / 'upgrade-log').exists()
    assert minor('stage', sha).returncode == 0
    assert digest(staged_image) == sha


@pytest.fixture
def synthetic_cluster(tmp_path, monkeypatch):
    """Use the real Ansible playbooks with SSH and API responses from a local fixture."""
    monkeypatch.setenv('CLUSTER', str(tmp_path))
    (tmp_path / 'apis.json').write_text(json.dumps({f'cp{i}': OLD for i in range(1, 4)}))
    (tmp_path / 'stored').write_text(OLD)
    (tmp_path / 'reprovision').mkdir()
    (tmp_path / 'reprovision/ignition-worker-reprovision-minor.json').write_text(
        json.dumps(
            {
                'storage': {
                    'files': [],
                    'links': [
                        {
                            'path': '/etc/extensions/kubernetes.raw',
                            'target': f'/opt/extensions/kubernetes/{IMAGE}',
                            'overwrite': True,
                        }
                    ],
                }
            }
        )
    )
    ssh = tmp_path / 'ssh'
    executable(
        ssh,
        f"""#!/usr/bin/env python3
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

directory = Path(os.environ['CLUSTER'])
host = next(arg for arg in sys.argv if arg in ('cp1', 'cp2', 'cp3', 'worker'))
command = sys.argv[-1]
versions_file = directory / 'apis.json'
apis = json.loads(versions_file.read_text())
if 'get nodes -l' in command:
    print('\\n'.join(apis))
elif 'get --raw /version' in command:
    print(json.dumps({{'gitVersion': apis[host]}}))
elif 'get configmap kubeadm-config' in command:
    print((directory / 'stored').read_text())
elif 'kubelet --version' in command:
    print('Kubernetes {OLD}')
elif 'bash -s -- upgrade' in command:
    with (directory / 'called').open('a') as log:
        log.write(host + '\\n')
    if host == 'cp1':
        assert 'apply {TARGET} --yes' in command.splitlines()[0]
        (directory / 'stored').write_text('{TARGET}')
    else:
        assert ' node' in command.splitlines()[0]
    if host in apis:
        apis[host] = '{TARGET}'
        versions_file.write_text(json.dumps(apis))
elif 'prepare-activation' in command:
    print('Fixture reached verified activation staging')
    sys.exit(78)
elif 'flock -n' in command:
    script = shlex.split(command)[-1]
    subprocess.run(['/bin/sh', '-n', '-c', script], check=True)
    if 'for pending' in script:
        (directory / 'checked-patch-guard').touch()
elif not any(word in command for word in ('upgrade-pending', 'readlink -f')):
    sys.exit('Unexpected fixture command: ' + command)
""",
    )
    inventory = tmp_path / 'inventory'
    inventory.write_text(f"""[control_plane]
cp1 ansible_host=cp1
cp2 ansible_host=cp2
cp3 ansible_host=cp3
[workers]
worker ansible_host=worker
[k8s_nodes:children]
control_plane
workers
[k8s_nodes:vars]
ansible_ssh_executable={ssh}
kubernetes_version={TARGET}
kubernetes_sha256={'0' * 64}
""")

    def run(play, host, *extra_args):
        return subprocess.run(
            [
                'ansible-playbook',
                '-i',
                str(inventory),
                str(ANSIBLE / 'playbooks' / play),
                '--limit',
                host,
                *extra_args,
            ],
            text=True,
            capture_output=True,
            check=False,
        )

    return run, tmp_path


def test_mixed_api_versions_gate_order_and_activation(synthetic_cluster):
    run, cluster = synthetic_cluster
    assert run('kube-minor.yaml', 'cp2').returncode != 0
    assert not (cluster / 'called').exists()
    result = run('kube-minor.yaml', 'cp1')
    assert result.returncode == 0, result.stdout + result.stderr
    assert run('kube-minor.yaml', 'worker').returncode != 0
    activation_args = ('-e', f'output_dir={cluster}', '-e', 'activate_minor=true')
    result = run('reprovision.yaml', 'worker', *activation_args)
    assert result.returncode != 0
    assert 'refuse ordinary reprovision' in result.stdout.lower()
    assert 'Fixture reached verified activation staging' not in result.stdout
    for host in ('cp2', 'cp3', 'worker'):
        result = run('kube-minor.yaml', host)
        assert result.returncode == 0, result.stdout + result.stderr
    result = run('reprovision.yaml', 'worker', *activation_args)
    assert 'Fixture reached verified activation staging' in result.stdout, (
        result.stdout + result.stderr
    )
    assert (cluster / 'called').read_text().splitlines() == ['cp1', 'cp2', 'cp3', 'worker']


def test_patch_upgrade_guard_is_valid_shell(synthetic_cluster):
    run, cluster = synthetic_cluster
    result = run('kube-upgrade.yaml', 'cp1')
    assert (cluster / 'checked-patch-guard').exists(), result.stdout + result.stderr
