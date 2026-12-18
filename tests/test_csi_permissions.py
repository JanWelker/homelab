"""Keep vendored RBD plugin grants scoped to the features and credentials in use."""

from pathlib import Path

import yaml

PLATFORM = Path(__file__).parents[1] / 'payload/platform'


def rules_bound_to(plugin):
    path = PLATFORM / 'rook-ceph/csi-rbac.yaml'
    docs = [d for d in yaml.safe_load_all(path.read_text()) if d]
    roles = {(d['kind'], d['metadata']['name']): d for d in docs}
    for binding in docs:
        if not any(s['name'] == f'rbd-{plugin}-sa' for s in binding.get('subjects', [])):
            continue
        ref = binding['roleRef']
        for rule in roles[ref['kind'], ref['name']]['rules']:
            yield binding, rule


def secret_refs(parameters, keys):
    return {
        (
            parameters[f'csi.storage.k8s.io/{key}-secret-namespace'],
            parameters[f'csi.storage.k8s.io/{key}-secret-name'],
        )
        for key in keys
    }


def test_rbd_plugin_credential_scope():
    cluster = yaml.safe_load((PLATFORM / 'rook-ceph-cluster/application.yaml').read_text())
    pools = cluster['spec']['source']['helm']['valuesObject']['cephBlockPools']
    storage = next(p['storageClass']['parameters'] for p in pools if p['name'] == 'rbd-pool')
    snapshot = yaml.safe_load((PLATFORM / 'backup/volumesnapshotclass.yaml').read_text())
    controller = secret_refs(storage, ('provisioner', 'controller-expand')) | secret_refs(
        snapshot['parameters'], ('snapshotter',)
    )
    node = secret_refs(storage, ('provisioner', 'node-stage'))
    for plugin, expected in (
        ('ctrlplugin', controller),
        ('nodeplugin', node),
    ):
        reads = set()
        for binding, rule in rules_bound_to(plugin):
            assert '*' not in rule['apiGroups']
            if '' not in rule['apiGroups']:
                continue
            resources = set(rule['resources'])
            assert resources.isdisjoint(
                {'*', 'serviceaccounts', 'serviceaccounts/token', '*/token'}
            )
            if 'secrets' in resources:
                assert binding['kind'] == 'RoleBinding'
                assert rule['verbs'] == ['get']
                reads.update(
                    (binding['metadata']['namespace'], name) for name in rule['resourceNames']
                )
        assert reads == expected


def test_rbd_controller_omits_grants_for_disabled_features():
    driver_path = PLATFORM / 'rook-ceph/csi-driver.yaml'
    driver = next(d for d in yaml.safe_load_all(driver_path.read_text()) if d['kind'] == 'Driver')
    assert driver['spec']['snapshotPolicy'] == 'volumeSnapshot'

    optional_groups = {
        'authentication.k8s.io',
        'authorization.k8s.io',
        'cbt.storage.k8s.io',
        'csiaddons.openshift.io',
        'groupsnapshot.storage.k8s.io',
        'groupsnapshot.storage.openshift.io',
        'replication.storage.openshift.io',
    }
    for _, rule in rules_bound_to('ctrlplugin'):
        assert optional_groups.isdisjoint(rule['apiGroups'])
