"""Compare the platform ACL with the workload paths Authentik actually consumes."""

import json
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / 'payload/platform'


def test_workload_grants_match_named_oidc_readers():
    stores = yaml.safe_load_all((PLATFORM / 'openbao/cluster-secret-store.yaml').read_text())
    store = next(
        obj
        for obj in stores
        if obj and obj['kind'] == 'ClusterSecretStore' and obj['metadata']['name'] == 'openbao-apps'
    )
    workloads = {ns for rule in store['spec']['conditions'] for ns in rule['namespaces']}
    expected = set()
    for path in (PLATFORM / 'authentik').glob('secrets-*.yaml'):
        namespace = path.stem.removeprefix('secrets-')
        spec = yaml.safe_load(path.read_text())['spec']
        assert namespace in workloads and spec['secretStoreRef']['name'] == 'openbao'
        assert {item['remoteRef']['key'] for item in spec['data']} == {f'{namespace}/oidc'}
        expected.add(f'kv/data/{namespace}/oidc')

    # The platform ACL uses only literal KV paths and capability lists. Fail
    # on unfamiliar syntax rather than silently skipping a new kind of grant.
    acl = (ROOT / 'scripts/lib/bao-platform.hcl').read_text()
    stanza = re.compile(r'path "([^"]+)"\s*\{\s*capabilities\s*=\s*(\[[^]]*\])\s*\}')
    assert not stanza.sub('', acl).strip()
    granted = set()
    for key, capabilities in stanza.findall(acl):
        assert re.fullmatch(r'kv/(data|metadata)/[a-z0-9-]+/[^/]+', key), key
        if key.split('/')[2] in workloads or key.endswith('/oidc'):
            assert json.loads(capabilities) == ['read'], key
            granted.add(key)
    assert granted == expected
