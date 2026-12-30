import runpy

import pytest

job = runpy.run_path('.agents/skills/selinux-denials/arc_canary.py')['job']
IMAGE = 'quay.io/buildah/stable@sha256:' + 'a' * 64


def test_arc_smoke_job():
    manifest = job('idun', IMAGE)
    assert manifest['metadata']['namespace'] == 'arc-jobs'
    spec = manifest['spec']
    assert spec['backoffLimit'] == 0
    assert spec['activeDeadlineSeconds'] < 600
    pod = spec['template']['spec']
    assert pod['nodeSelector']['kubernetes.io/hostname'] == 'idun'
    assert pod['automountServiceAccountToken'] is False
    assert all('emptyDir' in volume for volume in pod['volumes'])
    assert 'seLinuxOptions' not in pod['securityContext']
    (container,) = pod['containers']
    assert container['securityContext'] == {
        'seccompProfile': {'type': 'Localhost', 'localhostProfile': 'operator/arc-jobs.json'}
    }
    assert container['image'] == IMAGE
    assert '--pull=never' in container['command'][-1]
    assert 'push' not in container['command'][-1]


@pytest.mark.parametrize(
    ('node', 'image'),
    [('odin', IMAGE), ('unknown', IMAGE), ('idun', 'quay.io/buildah/stable:latest')],
)
def test_invalid_target(node, image):
    with pytest.raises(ValueError):
        job(node, image)
