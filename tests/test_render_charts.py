"""Tests for the parts of scripts/render-charts.py that emulate Argo CD offline."""

import importlib.util
import pathlib

import pytest

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / 'scripts' / 'render-charts.py'
spec = importlib.util.spec_from_file_location('render_charts', SCRIPT)
render = importlib.util.module_from_spec(spec)
spec.loader.exec_module(render)


def test_drop_nulls_keeps_everything_but_null_values():
    values = {'pdb': {'minAvailable': None, 'maxUnavailable': 1}, 'list': [{'a': None}, 2]}
    assert render.drop_nulls(values) == {'pdb': {'maxUnavailable': 1}, 'list': [{}, 2]}


@pytest.mark.parametrize(
    ('name', 'pattern', 'matched'),
    [
        ('application.yaml', '{application.yaml,values.yaml}', True),
        ('values.yaml', '{application.yaml,values.yaml}', True),
        ('gateway.yaml', '{application.yaml,values.yaml}', False),
        ('application.yaml', 'application.yaml', True),
        ('network-policies/argocd.yaml', 'application.yaml', False),
    ],
)
def test_brace_match(name, pattern, matched):
    assert render.brace_match(name, pattern) is matched


def test_duplicate_key_fails_the_render():
    text = 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n  name: b\n'
    with pytest.raises(render.RenderError, match='duplicate key'):
        render.load_all(text, 'test')


def test_equals_sign_loads_as_a_string():
    text = 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\ndata:\n  op: =\n'
    assert render.load_all(text, 'test')[0]['data']['op'] == '='


def test_directory_file_without_objects_is_skipped():
    assert render.load_all('image:\n  tag: v1\n', 'values.yaml', lenient=True) == []


def test_mixed_file_fails_even_in_a_directory():
    text = 'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: a\n---\nfoo: bar\n'
    with pytest.raises(render.RenderError):
        render.load_all(text, 'mixed.yaml', lenient=True)


def test_list_is_unpacked():
    text = 'apiVersion: v1\nkind: List\nitems:\n- apiVersion: v1\n  kind: ConfigMap\n'
    assert [o['kind'] for o in render.load_all(text, 'test')] == ['ConfigMap']


@pytest.mark.parametrize(
    ('hook', 'skipped'),
    [('test', True), ('test-success', True), ('pre-install,pre-upgrade', False), ('', False)],
)
def test_only_test_hooks_are_left_out(hook, skipped):
    obj = {'kind': 'Pod', 'metadata': {'annotations': {'helm.sh/hook': hook} if hook else {}}}
    assert render.is_test_hook(obj) is skipped


def test_namespaced_objects_get_the_destination_namespace():
    app = {'spec': {'destination': {'namespace': 'logging'}}}
    objects = [
        {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'a'}},
        {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'b', 'namespace': 'x'}},
        {'apiVersion': 'rbac.authorization.k8s.io/v1', 'kind': 'ClusterRole', 'metadata': {}},
        {'apiVersion': 'example.com/v1', 'kind': 'Global', 'metadata': {}},
    ]
    scoped = render.CLUSTER_SCOPED | {('example.com', 'Global')}
    render.set_namespaces(app, objects, scoped)
    assert [o['metadata'].get('namespace') for o in objects] == ['logging', 'x', None, None]


def test_served_apis_come_from_crds_and_apiservices():
    crd = {
        'kind': 'CustomResourceDefinition',
        'spec': {
            'group': 'example.com',
            'scope': 'Cluster',
            'names': {'kind': 'Thing'},
            'versions': [{'name': 'v1', 'served': True}, {'name': 'v0', 'served': False}],
        },
    }
    service = {'kind': 'APIService', 'spec': {'group': 'metrics.k8s.io', 'version': 'v1beta1'}}
    apis, cluster = render.served_apis([[crd, service]])
    assert apis == ['example.com/v1', 'example.com/v1/Thing', 'metrics.k8s.io/v1beta1']
    assert cluster == {('example.com', 'Thing')}


@pytest.fixture
def chart_app(tmp_path, monkeypatch):
    (tmp_path / 'application.yaml').write_text(
        'kind: Application\n'
        'metadata: {name: example}\n'
        'spec:\n'
        '  source: {chart: example}\n'
        '  destination: {namespace: monitoring}\n'
    )
    monkeypatch.setattr(render, 'ROOT', tmp_path)
    monkeypatch.setattr(render.Renderer, 'chart', lambda self, source: tmp_path / 'chart.tgz')
    return tmp_path


def test_render_all_combines_chart_and_operator_apis(chart_app, monkeypatch):
    # One Application both ships a CRD and registers another at runtime.
    crd = (
        'apiVersion: apiextensions.k8s.io/v1\nkind: CustomResourceDefinition\n'
        'spec:\n  group: example.com\n  names: {kind: Global}\n'
        '  scope: Cluster\n  versions: [{name: v1, served: true}]\n'
    )
    operator = render.load_all(crd.replace('Global', 'Runtime'), 'operator')
    monkeypatch.setattr(render.Renderer, 'operator_crds', lambda self, app: operator)

    def helm(self, args, cwd=None):
        apis = {args[i + 1] for i, arg in enumerate(args) if arg == '--api-versions'}
        if not {'example.com/v1/Global', 'example.com/v1/Runtime'} <= apis:
            return crd
        return crd + (
            '---\napiVersion: example.com/v1\nkind: Global\nmetadata: {name: root}\n'
            '---\napiVersion: v1\nkind: Service\nmetadata: {name: metrics}\n'
        )

    monkeypatch.setattr(render.Renderer, 'run', helm)
    _, objects, _, failures = render.render_all(['application.yaml'], chart_app)
    assert not failures
    _, global_object, service = objects['example']
    assert 'namespace' not in global_object['metadata']
    assert service['metadata']['namespace'] == 'monitoring'


def test_second_render_cannot_clear_operator_discovery_failure(chart_app, monkeypatch):
    def fail(self, app):
        raise render.RenderError('checkout failed')

    monkeypatch.setattr(render.Renderer, 'operator_crds', fail)
    monkeypatch.setattr(render.Renderer, 'run', lambda self, args, cwd=None: '')
    _, _, _, failures = render.render_all(['application.yaml'], chart_app)
    assert 'checkout failed' in failures['example']


def test_value_files_resolve_through_the_ref_source(tmp_path):
    (tmp_path / 'values.yaml').write_text('a: 1\n')
    helm = {'valueFiles': ['$values/values.yaml']}
    assert render.value_files(helm, {'values': str(tmp_path)}) == [str(tmp_path / 'values.yaml')]
    with pytest.raises(render.RenderError, match='does not exist'):
        render.value_files({'valueFiles': ['$values/missing.yaml']}, {'values': str(tmp_path)})
    assert (
        render.value_files(
            {'valueFiles': ['$values/missing.yaml'], 'ignoreMissingValueFiles': True},
            {'values': str(tmp_path)},
        )
        == []
    )


def test_default_globs_are_the_applicationset_generator_paths():
    globs = render.default_globs()
    assert 'payload/platform/*/application.yaml' in globs
    assert 'payload/argocd/application.yaml' in globs
    assert all(any(render.ROOT.glob(g)) for g in globs)


def test_generated_application_copies_the_file():
    app = {
        'metadata': {'name': 'x', 'namespace': 'elsewhere', 'finalizers': ['f']},
        'spec': {'project': 'infra'},
    }
    generated = render.generated_application(app)
    assert generated['metadata']['namespace'] == 'argocd'
    assert generated['metadata']['finalizers'] == ['f']
    assert generated['spec'] == {'project': 'infra'}


def test_helm_charts_are_read_from_the_kustomization(tmp_path):
    assert render.kustomization(tmp_path) is None
    assert render.helm_charts(tmp_path) == []
    (tmp_path / 'kustomization.yaml').write_text('helmCharts:\n  - name: a\n    version: 1.0.0\n')
    assert render.kustomization(tmp_path) == tmp_path / 'kustomization.yaml'
    assert render.helm_charts(tmp_path) == [{'name': 'a', 'version': '1.0.0'}]


def test_kustomize_inflates_helm_on_a_copy_with_the_cluster_versions(tmp_path, monkeypatch):
    base = tmp_path / 'base'
    base.mkdir()
    (base / 'kustomization.yaml').write_text('helmCharts:\n  - name: a\n')
    monkeypatch.setattr(render, 'kube_version', lambda: 'v1.37.0')
    renderer = render.Renderer(tmp_path / 'work')
    (tmp_path / 'work').mkdir()
    renderer.api_versions = ['example.com/v1']
    calls = []
    monkeypatch.setattr(renderer, 'run', lambda args, cwd=None: calls.append(args) or '')
    _, inflates = renderer.render_kustomize({}, base)
    assert inflates
    args = calls[0]
    assert args[args.index('--helm-kube-version') + 1] == 'v1.37.0'
    assert args[args.index('--helm-api-versions') + 1] == 'example.com/v1'
    assert '--enable-helm' in args
    overlay = pathlib.Path(args[2])
    assert (overlay / 'base' / 'kustomization.yaml').is_file()
    assert not (base / 'charts').exists()


def test_plain_kustomize_does_not_enable_helm(tmp_path, monkeypatch):
    base = tmp_path / 'base'
    base.mkdir()
    (base / 'kustomization.yaml').write_text('resources: []\n')
    monkeypatch.setattr(render, 'kube_version', lambda: 'v1.37.0')
    (tmp_path / 'work').mkdir()
    renderer = render.Renderer(tmp_path / 'work')
    calls = []
    monkeypatch.setattr(renderer, 'run', lambda args, cwd=None: calls.append(args) or '')
    assert renderer.render_kustomize({}, base) == ('', False)
    assert calls == [['kubectl', 'kustomize', calls[0][2]]]


def test_a_failed_chart_pull_is_reported_again_on_the_next_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(render, 'kube_version', lambda: 'v1.37.0')
    (tmp_path / 'work').mkdir()
    renderer = render.Renderer(tmp_path / 'work')

    def fail(args, cwd=None):
        raise render.RenderError('helm pull a failed: timeout')

    monkeypatch.setattr(render, 'PULL_PAUSE', 0)
    monkeypatch.setattr(renderer, 'run', fail)
    source = {'repoURL': 'https://charts.example.com', 'chart': 'a', 'targetRevision': '1.0.0'}
    for _ in range(2):
        with pytest.raises(render.RenderError, match='timeout'):
            renderer.chart(source)


def test_a_chart_pull_is_retried(tmp_path, monkeypatch):
    monkeypatch.setattr(render, 'kube_version', lambda: 'v1.37.0')
    monkeypatch.setattr(render, 'PULL_PAUSE', 0)
    (tmp_path / 'work').mkdir()
    renderer = render.Renderer(tmp_path / 'work')
    calls = []

    def flaky(args, cwd=None):
        calls.append(args)
        if len(calls) < 3:
            raise render.RenderError('helm pull a failed: 618 jwt:expired')
        (cwd / 'a-1.0.0.tgz').touch()
        return ''

    monkeypatch.setattr(renderer, 'run', flaky)
    source = {'repoURL': 'https://charts.example.com', 'chart': 'a', 'targetRevision': '1.0.0'}
    assert renderer.chart(source).name == 'a-1.0.0.tgz'
    assert len(calls) == 3
