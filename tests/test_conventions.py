"""The repository's documented rules, checked against what Argo CD will apply.

The Application checks read the `application.yaml` files. The rest read the
output of `scripts/render-charts.py --out <dir>`, from $RENDERED_DIR or
output/rendered, and skip when neither exists; the Server Dry Run workflow
renders first and runs this file. Each assertion names the page that
documents its rule. An exception is an ALLOWED entry with its reason; an
entry nothing matches any more fails too, so the list cannot rot.
"""

import fnmatch
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = 'https://homelab.wlkr.ch'
APPS_DOCS = 'https://homelab-apps.wlkr.ch'
RENDERED = pathlib.Path(os.environ.get('RENDERED_DIR', ROOT / 'output' / 'rendered'))

spec = importlib.util.spec_from_file_location('render_charts', ROOT / 'scripts/render-charts.py')
render = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render)

WORKLOADS = {'Pod', 'Deployment', 'StatefulSet', 'DaemonSet', 'ReplicaSet', 'Job', 'CronJob'}
PRIORITY_CLASSES = 'payload/platform/security/priority-classes.yaml'
CRITICAL_OWNERS = {
    'argocd',
    'argocd-projects',
    'authentik',
    'backup',
    'cilium',
    'cloudnative-pg',
    'kube-prometheus-stack',
    'logging',
    'loki',
    'openbao',
    'rook-ceph',
    'rook-ceph-cluster',
    'rook-ceph-operator',
    'security',
    'velero',
    'workloads',
}
SYNC_OPTIONS = 'argocd.argoproj.io/sync-options'

# Exceptions, by the identifier each check prints, with the reason.
ALLOWED = {
    'automount': {
        'backup: CronJob backup/openbao-snapshot as openbao-snapshot': (
            'no API access, but it logs in to OpenBao with the token through Kubernetes auth'
        ),
        'external-secrets: Deployment external-secrets/external-secrets-webhook'
        ' as external-secrets-webhook': 'needs the in-cluster config to start at all',
        'rook-ceph-cluster: Deployment rook-ceph/rook-ceph-tools as rook-ceph-default': (
            'the chart offers no switch for rook-ceph-default'
        ),
    },
    'cpu-limits': {
        'cilium: DaemonSet kube-system/cilium'
        ' spec.template.spec.initContainers[5].resources.limits.cpu': (
            'install-cni-binaries copies files and exits; unsetting it rolls every Cilium'
            ' agent, so it goes with the next Cilium bump'
        ),
    },
    'chart-network-policies': {},
    'route-headers': {},
    'route-parents': {},
    'namespace-policies': {},
}


def documented(violations, rule, doc):
    """Assert violations are exactly the allowed ones, naming the doc."""
    allowed = ALLOWED[rule]
    unexpected = sorted(set(violations) - set(allowed))
    stale = sorted(set(allowed) - set(violations))
    assert not unexpected, f'{rule}, see {doc}:\n  ' + '\n  '.join(unexpected)
    assert not stale, f'{rule}: allowed but no longer found, drop from ALLOWED:\n  ' + '\n  '.join(
        stale
    )


@pytest.fixture(scope='module')
def rendered():
    """{application: objects} from the render, without the operator CRDs."""
    if not RENDERED.is_dir():
        pytest.skip(f'render first: uv run scripts/render-charts.py --out {RENDERED}')
    apps = {}
    for path in sorted(RENDERED.glob('*.yaml')):
        if path.stem == 'platform' or path.stem.endswith('.operator-crds'):
            continue
        apps[path.stem] = [doc for doc in yaml.safe_load_all(path.read_text()) if doc]
    return apps


def objects(rendered, *kinds):
    for app, objs in rendered.items():
        for obj in objs:
            if not kinds or obj['kind'] in kinds:
                yield app, obj


def ref(app, obj):
    metadata = obj.get('metadata', {})
    namespace = metadata.get('namespace')
    name = f'{namespace}/{metadata.get("name")}' if namespace else metadata.get('name')
    return f'{app}: {obj["kind"]} {name}'


def pod_spec(obj):
    """The pod spec a workload object runs, or None."""
    if obj['kind'] == 'Pod':
        return obj.get('spec')
    if obj['kind'] == 'CronJob':
        return obj['spec']['jobTemplate']['spec']['template'].get('spec')
    return obj['spec']['template'].get('spec')


def containers(spec):
    return (spec.get('initContainers') or []) + (spec.get('containers') or [])


# --- Applications -----------------------------------------------------------


@pytest.mark.skipif(not shutil.which('make'), reason='make is available in the server dry-run job')
@pytest.mark.parametrize(
    ('target', 'helm_releases'),
    [
        ('install-cilium', ['cilium']),
        ('install-argo', ['argocd']),
        ('bootstrap', ['cilium', 'argocd']),
    ],
)
def test_bootstrap_seeds_priority_classes_before_helm(target, helm_releases):
    commands = subprocess.run(
        ['make', '-n', '-j4', target, 'KUBECONFIG=/dev/null'],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    seed = f'kubectl apply --server-side -f {PRIORITY_CLASSES}'
    position = 0
    for release in helm_releases:
        seeded = commands.index(seed, position)
        position = commands.index(f'helm upgrade --install {release} ', seeded)
        assert commands.count(f'helm upgrade --install {release} ') == 1
    if target == 'bootstrap':
        assert position < commands.index('kubectl apply -f payload/argocd/application.yaml')


def test_platform_application_retirement_is_explicit():
    appset = yaml.safe_load((ROOT / 'payload/argocd/applicationset-platform.yaml').read_text())
    policy = appset['spec']['syncPolicy']
    assert policy['applicationsSync'] == 'create-update'
    assert policy['preserveResourcesOnDeletion'] is True
    assert 'get .metadata "finalizers" | default list | toJson' in appset['spec']['templatePatch']

    apps = {app['metadata']['name']: app for _, app in render.applications(render.default_globs())}
    assert CRITICAL_OWNERS <= apps.keys(), 'review retirement before dropping a critical identity'
    for name in CRITICAL_OWNERS:
        finalizers = apps[name]['metadata'].get('finalizers') or []
        keys = {finalizer.partition('/')[0] for finalizer in finalizers}
        assert 'resources-finalizer.argocd.argoproj.io' not in keys, name


def test_every_application_has_the_same_sync_policy():
    found = {}
    for path, app in render.applications(render.default_globs()):
        policy = app['spec'].get('syncPolicy') or {}
        automated, retry = policy.get('automated'), policy.get('retry')
        expected_prune = app['metadata']['name'] != 'kube-vip'
        assert automated == {'prune': expected_prune, 'selfHeal': True}, (
            f'{path}: automated must be prune: {expected_prune}, selfHeal: true; '
            f'see {DOCS}/architecture/gitops/#sync-policy'
        )
        found.setdefault(json.dumps(retry, sort_keys=True), []).append(str(path))
    assert 'null' not in found, (
        f'no retry block in {found.get("null")}; see {DOCS}/architecture/gitops/#sync-policy'
    )
    assert len(found) == 1, (
        f'retry blocks differ, copy one from a sibling: {found}; '
        f'see {DOCS}/architecture/gitops/#sync-policy'
    )


# --- Rendered objects -------------------------------------------------------


def test_bootstrap_pod_priorities_are_available_including_helm_hooks(rendered):
    seeded = {
        obj['metadata']['name']
        for obj in yaml.safe_load_all((ROOT / PRIORITY_CLASSES).read_text())
        if obj['kind'] == 'PriorityClass'
    }
    assert seeded == {
        obj['metadata']['name']
        for app, obj in objects(rendered, 'PriorityClass')
        if app == 'security'
    }
    available = seeded | {'system-cluster-critical', 'system-node-critical', None, ''}
    hooks = set()
    for app in ('argocd', 'cilium'):
        for _, obj in objects({app: rendered[app]}, *WORKLOADS):
            priority = pod_spec(obj).get('priorityClassName')
            assert priority in available, f'{ref(app, obj)}: unseeded PriorityClass {priority}'
            hook = obj['metadata'].get('annotations', {}).get('helm.sh/hook', '')
            if obj['kind'] == 'Job' and 'pre-install' in hook.split(','):
                hooks.add(app)
    assert 'argocd' in hooks


def test_render_enables_platform_retirement_policy(rendered):
    params = next(
        obj['data']
        for _, obj in objects({'argocd': rendered['argocd']}, 'ConfigMap')
        if obj['metadata']['name'] == 'argocd-cmd-params-cm'
    )
    key = 'applicationsetcontroller.enable.policy.override'
    assert params[key] == 'true'
    deployment = next(
        obj
        for _, obj in objects({'argocd': rendered['argocd']}, 'Deployment')
        if obj['metadata']['name'] == 'argocd-applicationset-controller'
    )
    assert any(
        var.get('valueFrom', {}).get('configMapKeyRef', {}).get('key') == key
        for container in pod_spec(deployment)['containers']
        for var in container.get('env', [])
        if var['name'] == 'ARGOCD_APPLICATIONSET_CONTROLLER_ENABLE_POLICY_OVERRIDE'
    )


def test_rendered_namespaces_and_state_have_both_retention_guards(rendered):
    namespaces = {obj['metadata']['name'] for _, obj in objects(rendered, 'Namespace')}
    assert {
        'argocd',
        'authentik',
        'backup',
        'cilium-secrets',
        'logging',
        'monitoring',
        'openbao',
        'rook-ceph',
    } <= namespaces
    kinds = {'AppProject', 'Cluster', 'Namespace', 'ObjectBucketClaim', 'PersistentVolumeClaim'}
    retained = list(objects(rendered, *kinds, 'Alertmanager', 'Prometheus'))
    stateful = [
        (app, obj) for app, obj in objects(rendered, 'StatefulSet') if app in {'loki', 'openbao'}
    ]
    assert {app for app, _ in stateful} == {'loki', 'openbao'}
    assert kinds | {'Alertmanager', 'Prometheus'} <= {obj['kind'] for _, obj in retained}
    for app, obj in retained + stateful:
        annotations = obj['metadata'].get('annotations') or {}
        options = annotations.get(SYNC_OPTIONS, '').split(',')
        assert {'Prune=false', 'Delete=false'} <= set(options), ref(app, obj)
    for app, obj in stateful:
        policy = obj['spec'].get('persistentVolumeClaimRetentionPolicy', {})
        assert policy.get('whenDeleted', 'Retain') == 'Retain', ref(app, obj)
        assert policy.get('whenScaled', 'Retain') == 'Retain', ref(app, obj)


def test_rook_pool_and_store_require_explicit_prune_approval(rendered):
    app = yaml.safe_load((ROOT / 'payload/platform/rook-ceph-cluster/application.yaml').read_text())
    assert {'Prune=confirm', 'Delete=false'} <= set(app['spec']['syncPolicy']['syncOptions'])
    kinds = {obj['kind'] for obj in rendered['rook-ceph-cluster']}
    assert {'CephCluster', 'CephBlockPool', 'CephObjectStore'} <= kinds


def test_velero_writes_to_nas_and_keeps_ceph_for_recovery(rendered):
    velero = rendered['velero']
    locations = {
        o['metadata']['name']: o['spec'] for o in velero if o['kind'] == 'BackupStorageLocation'
    }
    assert set(locations) == {'default', 'nas'}
    assert [name for name, spec in locations.items() if spec.get('default')] == ['nas']
    assert all(spec['accessMode'] == 'ReadWrite' for spec in locations.values())
    [server] = [o for o in velero if o['kind'] == 'Deployment']
    [container] = [c for c in pod_spec(server)['containers'] if c['name'] == 'velero']
    assert '--default-backup-storage-location=nas' in container['args']

    schedules = {o['metadata']['name']: o['spec'] for o in velero if o['kind'] == 'Schedule'}
    assert set(schedules) == {'velero-daily', 'velero-sessions'}
    for spec in schedules.values():
        assert not spec.get('paused')
        assert spec['template']['storageLocation'] == 'nas'
        assert spec['template']['snapshotMoveData'] is True
    daily = schedules['velero-daily']['template']
    sessions = schedules['velero-sessions']['template']
    assert daily['includedNamespaces'] == ['*']
    assert set(daily['excludedNamespaces']) == {'backup', 'kube-system', 'trivy-system', 'claude-*'}
    assert sessions['includedNamespaces'] == ['claude-*']
    assert 'secrets' in sessions['excludedNamespaceScopedResources']


def test_velero_skips_generated_ceph_keys(rendered):
    """Rook needs the user definition to regenerate its Secret on recovery."""
    exclude = 'velero.io/exclude-from-backup'
    for app, user in objects(rendered, 'CephObjectStoreUser'):
        if user['metadata']['namespace'] == 'backup':  # Already outside both schedules.
            continue
        labels = user['spec'].get('secretTemplate', {}).get('labels', {})
        assert labels.get(exclude) == 'true', ref(app, user)
        assert exclude not in user['metadata'].get('labels', {}), ref(app, user)


def test_database_claim_reserves_its_secret_and_configmap(rendered):
    """Rook replaces both on reconciliation. See rook-ceph.md#requesting-a-bucket."""
    reserved = set()
    for app, claim in objects(rendered, 'ObjectBucketClaim'):
        metadata = claim['metadata']
        if metadata['name'] != 'db-archive':
            continue
        namespace = metadata['namespace']
        assert claim['spec']['bucketName'] == f'{namespace}-db', ref(app, claim)
        assert 'velero.io/exclude-from-backup' not in metadata.get('labels', {}), ref(app, claim)
        reserved.add((namespace, metadata['name']))
    assert ('authentik', 'db-archive') in reserved

    for app, obj in objects(rendered, 'ConfigMap', 'Secret', 'ExternalSecret', 'Certificate'):
        metadata = obj['metadata']
        name = metadata['name']
        if obj['kind'] == 'ExternalSecret':
            name = obj['spec'].get('target', {}).get('name') or name
        elif obj['kind'] == 'Certificate':
            name = obj['spec']['secretName']
        assert (metadata.get('namespace'), name) not in reserved, ref(app, obj)


def test_velero_covers_database_volumes(rendered):
    """The NAS recovery path needs every instance PVC, including replicas."""
    daily = next(
        obj['spec']['template']
        for obj in rendered['velero']
        if obj['kind'] == 'Schedule' and obj['metadata']['name'] == 'velero-daily'
    )
    assert daily.get('snapshotVolumes') is not False
    assert set(daily['excludedResources']) == {'events', 'events.events.k8s.io'}
    assert not any(
        daily.get(key)
        for key in (
            'includedResources',
            'includedNamespaceScopedResources',
            'excludedNamespaceScopedResources',
            'labelSelector',
            'orLabelSelectors',
            'resourcePolicy',
        )
    )
    sources = dict(rendered)
    apps = pathlib.Path(os.environ.get('HOMELAB_APPS') or ROOT.parent / 'homelab-apps')
    if 'HOMELAB_APPS' in os.environ or apps.is_dir():
        databases = list(apps.glob('*/database.yaml'))
        assert databases, f'No workload database manifests found in {apps}'
        for path in databases:
            sources[str(path)] = [obj for obj in yaml.safe_load_all(path.read_text()) if obj]
    for app, obj in objects(sources, 'Cluster', 'PersistentVolumeClaim'):
        metadata = obj['metadata']
        labels = metadata.get('labels', {})
        group = obj['apiVersion'].partition('/')[0]
        if obj['kind'] == 'Cluster' and group == 'postgresql.cnpg.io':
            inherited = obj['spec'].get('inheritedMetadata', {}).get('labels', {})
            assert 'velero.io/exclude-from-backup' not in inherited, ref(app, obj)
        elif obj['kind'] != 'PersistentVolumeClaim' or 'cnpg.io/cluster' not in labels:
            continue
        assert 'velero.io/exclude-from-backup' not in labels, ref(app, obj)
        assert not any(
            fnmatch.fnmatchcase(metadata['namespace'], pattern)
            for pattern in daily['excludedNamespaces']
        ), ref(app, obj)


def cpu_limits(value, path=''):
    """Every path in an object where a `limits` mapping names cpu."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key == 'limits' and isinstance(child, dict) and 'cpu' in child:
                yield f'{path}.limits.cpu'
            yield from cpu_limits(child, f'{path}.{key}')
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from cpu_limits(child, f'{path}[{index}]')


def test_no_cpu_limits(rendered):
    violations = [
        f'{ref(app, obj)} {path}'
        for app, obj in objects(rendered)
        if obj['kind'] != 'CustomResourceDefinition'
        for path in cpu_limits(obj.get('spec', {}), 'spec')
    ]
    documented(violations, 'cpu-limits', f'{DOCS}/platform/#resource-sizing')


def bound_service_accounts(rendered):
    """(namespace, name) of every ServiceAccount a binding names, and bound namespaces."""
    accounts, namespaces = set(), set()
    for _, binding in objects(rendered, 'RoleBinding', 'ClusterRoleBinding'):
        for subject in binding.get('subjects') or []:
            if subject.get('kind') == 'ServiceAccount':
                namespace = subject.get('namespace') or binding['metadata'].get('namespace')
                accounts.add((namespace, subject['name']))
            elif subject.get('kind') == 'Group' and subject['name'] in {
                'system:serviceaccounts',
                'system:authenticated',
            }:
                namespaces.add('*')
            elif subject.get('kind') == 'Group' and subject['name'].startswith(
                'system:serviceaccounts:'
            ):
                namespaces.add(subject['name'].removeprefix('system:serviceaccounts:'))
    return accounts, namespaces


def test_pods_without_api_access_mount_no_token(rendered):
    accounts = {
        (obj['metadata'].get('namespace'), obj['metadata']['name']): obj
        for _, obj in objects(rendered, 'ServiceAccount')
    }
    bound, bound_namespaces = bound_service_accounts(rendered)
    violations = []
    for app, obj in objects(rendered, *WORKLOADS):
        spec = pod_spec(obj) or {}
        namespace = obj['metadata'].get('namespace')
        name = spec.get('serviceAccountName') or 'default'
        mount = spec.get('automountServiceAccountToken')
        if mount is None:
            mount = (accounts.get((namespace, name)) or {}).get('automountServiceAccountToken')
        if mount is False:
            continue
        if (namespace, name) in bound or {namespace, '*'} & bound_namespaces:
            continue
        violations.append(f'{ref(app, obj)} as {name}')
    documented(
        violations, 'automount', f'{DOCS}/platform/security-policies/#default-serviceaccount-tokens'
    )


def https_listeners(rendered):
    """(gateway namespace, gateway, listener) for every HTTPS listener rendered here."""
    return {
        (gateway['metadata'].get('namespace'), gateway['metadata']['name'], listener['name'])
        for _, gateway in objects(rendered, 'Gateway')
        for listener in gateway['spec'].get('listeners', [])
        if listener.get('protocol') == 'HTTPS'
    }


def sets_hsts(rule):
    for route_filter in rule.get('filters') or []:
        modifier = route_filter.get('responseHeaderModifier') or {}
        headers = (modifier.get('set') or []) + (modifier.get('add') or [])
        if route_filter.get('type') == 'ResponseHeaderModifier' and any(
            h.get('name', '').lower() == 'strict-transport-security' for h in headers
        ):
            return True
    return False


def test_https_routes_carry_the_security_headers(rendered):
    listeners = https_listeners(rendered)
    violations = []
    for app, route in objects(rendered, 'HTTPRoute'):
        namespace = route['metadata'].get('namespace')
        on_https = any(
            (parent.get('namespace', namespace), parent['name'], parent.get('sectionName'))
            in listeners
            for parent in route['spec'].get('parentRefs') or []
        )
        if not on_https:
            continue
        violations += [
            f'{ref(app, route)} rule {index}'
            for index, rule in enumerate(route['spec'].get('rules') or [])
            if not sets_hsts(rule)
        ]
    documented(violations, 'route-headers', f'{DOCS}/platform/gateway-api/#usage')


def test_route_parents_are_spelled_out(rendered):
    violations = []
    for app, route in objects(rendered, 'HTTPRoute', 'GRPCRoute', 'TLSRoute'):
        for parent in route['spec'].get('parentRefs') or []:
            missing = [
                field
                for field, value in (
                    ('group', 'gateway.networking.k8s.io'),
                    ('kind', 'Gateway'),
                    ('sectionName', None),
                )
                if field not in parent or (value and parent[field] != value)
            ]
            if missing:
                violations.append(f'{ref(app, route)} parent {parent["name"]}: {missing}')
    documented(
        violations,
        'route-parents',
        f'{APPS_DOCS}/conventions/#writing-an-httproute and {DOCS}/platform/gateway-api/#pitfalls',
    )


def test_charts_ship_no_network_policies(rendered):
    documented(
        [ref(app, obj) for app, obj in objects(rendered, 'NetworkPolicy')],
        'chart-network-policies',
        f'{DOCS}/platform/security-policies/#what-every-policy-contains',
    )


def test_every_namespace_with_pods_has_its_deny_pair(rendered):
    policies = {
        (obj['metadata'].get('namespace'), obj['metadata']['name'])
        for _, obj in objects(rendered, 'CiliumNetworkPolicy')
    }
    namespaces = {
        obj['metadata'].get('namespace')
        for _, obj in objects(rendered, *WORKLOADS)
        if not (pod_spec(obj) or {}).get('hostNetwork')
    }
    violations = [
        f'{namespace}: {name}'
        for namespace in sorted(namespaces - {'kube-system'})
        for name in ('default-ingress', 'default-egress')
        if (namespace, name) not in policies
    ]
    documented(
        violations,
        'namespace-policies',
        f'{DOCS}/platform/security-policies/#network-policies',
    )


def test_arc_builds_stays_isolated(rendered):
    namespaces = {obj['metadata']['name']: obj for _, obj in objects(rendered, 'Namespace')}
    for name in ('arc-jobs', 'arc-builds'):
        assert (
            namespaces[name]['metadata']['labels']['pod-security.kubernetes.io/enforce']
            == 'baseline'
        )
    bindings = [
        obj
        for _, obj in objects(rendered, 'RoleBinding', 'ClusterRoleBinding')
        if obj['metadata'].get('namespace') == 'arc-builds'
        or any(s.get('name') == 'arc-image-builder' for s in obj.get('subjects') or [])
    ]
    (binding,) = bindings
    assert binding['metadata']['namespace'] == 'arc-builds'
    assert binding['roleRef']['kind'] == 'Role'
    assert binding['roleRef']['name'] == 'arc-image-builder'
    assert binding['subjects'] == [
        {'kind': 'ServiceAccount', 'name': 'arc-image-builder', 'namespace': 'arc-runners'}
    ]
    policies = {
        obj['metadata']['name']: obj['spec']
        for _, obj in objects(rendered, 'CiliumNetworkPolicy')
        if obj['metadata'].get('namespace') == 'arc-builds'
    }
    assert policies['default-ingress']['ingressDeny'] == [{'fromEntities': ['all']}]
    (egress,) = policies['default-egress']['egress']
    assert egress['toPorts'] == [{'ports': [{'port': '443', 'protocol': 'TCP'}]}]
    assert {
        '10.0.0.0/8',
        '172.16.0.0/12',
        '192.168.0.0/16',
        '169.254.0.0/16',
        '100.64.0.0/10',
    } <= set(egress['toCIDRSet'][0]['except'])
    guards = {
        obj['kind']: obj['spec']
        for _, obj in objects(
            rendered, 'ValidatingAdmissionPolicy', 'ValidatingAdmissionPolicyBinding'
        )
        if obj['metadata']['name'] == 'arc-build-isolation'
    }
    policy = guards['ValidatingAdmissionPolicy']
    assert policy['failurePolicy'] == 'Fail'
    assert policy['matchConditions'][0]['expression'] == "request.namespace == 'arc-builds'"
    assert (
        'system:serviceaccount:arc-runners:arc-image-builder'
        in policy['validations'][0]['expression']
    )
    assert guards['ValidatingAdmissionPolicyBinding'] == {
        'policyName': 'arc-build-isolation',
        'validationActions': ['Deny'],
    }


def test_buildah_runner_requires_isolated_job_container(rendered):
    sets = {
        obj['metadata']['name']: obj['spec'] for _, obj in objects(rendered, 'AutoscalingRunnerSet')
    }
    builder = sets['homelab-buildah']
    assert builder['githubConfigUrl'] == sets['homelab']['githubConfigUrl']
    assert builder['maxRunners'] == 1
    spec = builder['template']['spec']
    assert spec['serviceAccountName'] == 'arc-image-builder'
    assert spec['automountServiceAccountToken'] is True
    (runner,) = spec['containers']
    env = {e['name']: e.get('value') for e in runner['env']}
    assert env['ACTIONS_RUNNER_REQUIRE_JOB_CONTAINER'] == 'true'
    assert env['ACTIONS_RUNNER_KUBERNETES_NAMESPACE'] == 'arc-builds'
    assert env['ACTIONS_RUNNER_CONTAINER_HOOKS']
    assert any(v.get('configMap', {}).get('name') == 'build-pod-template' for v in spec['volumes'])
    (template,) = [
        obj
        for _, obj in objects(rendered, 'ConfigMap')
        if obj['metadata']['name'] == 'build-pod-template'
    ]
    job = yaml.safe_load(template['data']['template.yaml'])['spec']
    assert job['automountServiceAccountToken'] is False
    assert job['containers'][0]['name'] == '$job'


def test_kured_gate_excludes_service_account_token(rendered):
    (spec,) = [
        pod_spec(obj)
        for _, obj in objects(rendered, 'DaemonSet')
        if obj['metadata'].get('namespace') == 'kured' and obj['metadata']['name'] == 'kured'
    ]
    path = '/var/run/secrets/kubernetes.io/serviceaccount'
    (gate,) = [c for c in spec['initContainers'] if c['name'] == 'maintenance-gate']
    (mask,) = [m for m in gate['volumeMounts'] if m['mountPath'] == path]
    assert mask['readOnly']
    assert {'name': mask['name'], 'emptyDir': {}} in spec['volumes']
    (daemon,) = [c for c in spec['containers'] if c['name'] == 'kured']
    assert all(m['mountPath'] != path for m in daemon.get('volumeMounts', []))


def test_network_policy_files_hold_their_own_namespace():
    directory = ROOT / 'payload/platform/security/network-policies'
    violations = []
    for path in sorted(directory.glob('*.yaml')):
        for obj in yaml.safe_load_all(path.read_text()):
            if (
                obj
                and obj['kind'] == 'CiliumNetworkPolicy'
                and obj['metadata'].get('namespace') != path.stem
            ):
                violations.append(f'{path.name}: {obj["metadata"]["name"]}')
    assert not violations, (
        f'one file per namespace, see {DOCS}/platform/security-policies/#network-policies: '
        f'{violations}'
    )


@pytest.mark.parametrize('name', ['cilium', 'cilium-envoy'], ids=['agent', 'envoy'])
def test_cilium_daemonset_updates_one_node_at_a_time(rendered, name):
    strategies = [
        obj['spec']['updateStrategy']
        for app, obj in objects(rendered, 'DaemonSet')
        if app == 'cilium'
        and obj['metadata'].get('namespace') == 'kube-system'
        and obj['metadata']['name'] == name
    ]
    assert len(strategies) == 1, f'expected exactly one rendered kube-system/{name} DaemonSet'
    strategy = strategies[0]
    rolling = strategy.get('rollingUpdate', {})
    assert strategy['type'] == 'RollingUpdate', name
    assert rolling.get('maxUnavailable') == 1, f'{name}: {strategy}'
    assert rolling.get('maxSurge', 0) == 0, f'{name}: {strategy}'


def test_hubble_redacts_url_queries_before_export(rendered):
    configs = [
        obj['data']
        for app, obj in objects(rendered, 'ConfigMap')
        if app == 'cilium' and obj['metadata']['name'] == 'cilium-config'
    ]
    assert len(configs) == 1, 'expected exactly one rendered cilium-config'
    assert configs[0].get('hubble-redact-enabled') == 'true'
    assert configs[0].get('hubble-redact-http-urlquery') == 'true'
