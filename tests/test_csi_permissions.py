"""A refresh of the vendored CSI roles must keep KMS-only grants out."""

from pathlib import Path

import yaml


def test_rbd_plugin_credential_scope():
    path = Path(__file__).parents[1] / 'payload/platform/rook-ceph/csi-rbac.yaml'
    docs = [d for d in yaml.safe_load_all(path.read_text()) if d]
    roles = {(d['kind'], d['metadata']['name']): d for d in docs}
    provisioner = 'rook-csi-rbd-provisioner'
    for plugin, expected in (
        ('ctrlplugin', {provisioner}),
        ('nodeplugin', {provisioner, 'rook-csi-rbd-node'}),
    ):
        reads = set()
        sa = f'rbd-{plugin}-sa'
        for binding in docs:
            if not any(s['name'] == sa for s in binding.get('subjects', [])):
                continue
            ref = binding['roleRef']
            role = roles[ref['kind'], ref['name']]
            for rule in role['rules']:
                if not set(rule['apiGroups']).intersection({'', '*'}):
                    continue
                resources = set(rule['resources'])
                assert resources.isdisjoint({'*', 'serviceaccounts/token', '*/token'})
                if 'secrets' in resources:
                    assert binding['kind'] == 'RoleBinding'
                    assert binding['metadata']['namespace'] == 'rook-ceph'
                    assert rule['verbs'] == ['get']
                    reads.update(rule['resourceNames'])
        assert reads == expected
