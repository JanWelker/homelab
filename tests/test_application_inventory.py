import importlib.util
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'application_inventory', ROOT / 'scripts/application-inventory.py'
)
inventory = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inventory)


@pytest.fixture(scope='module')
def generator():
    if os.environ.get('CHECK_APPLICATIONSET') != '1':
        pytest.skip('set CHECK_APPLICATIONSET=1 to exercise the pinned Argo CD implementation')
    cache = ROOT / 'output/application-inventory'
    cache.mkdir(parents=True, exist_ok=True)
    version, globbing = inventory.argo_version(ROOT)
    return inventory.build_generator(version, cache), globbing


@pytest.mark.parametrize(
    ('owner', 'paths', 'error'),
    [
        ('platform', ['payload/argocd/application.yaml'], 'matched no files'),
        ('apps', [], 'matched no files'),
        ('apps', ['example/application.yaml'], 'not apps'),
    ],
)
def test_real_generator_rejects_empty_globs_and_template_errors(
    tmp_path,
    generator,
    owner,
    paths,
    error,
):
    binary, globbing = generator
    template = ROOT / inventory.SETS[owner]
    repo_url = inventory.read_yaml(template)['spec']['generators'][0]['git']['repoURL']
    subprocess.run(['git', 'init', '--quiet', tmp_path], check=True)
    for path in paths:
        fixture = tmp_path / path
        fixture.parent.mkdir(parents=True, exist_ok=True)
        app = inventory.read_yaml(ROOT / 'payload/argocd/application.yaml')
        if owner == 'apps':
            app['spec']['project'] = 'sessions'  # Only claude-* directories may use it.
        fixture.write_text(yaml.safe_dump(app))
        subprocess.run(['git', '-C', tmp_path, 'add', '--', path], check=True)
    with pytest.raises(ValueError, match=error):
        inventory.run(binary, template, tmp_path, repo_url, 'HEAD', globbing)


def test_removal_requires_new_explicit_retirement():
    app = {'owner': 'argocd/platform'}
    base = {'argocd/old': app}
    retirement = {'argocd/platform:argocd/old': 'Completed the retirement in #123.'}
    with pytest.raises(ValueError, match='Missing explicit retirement'):
        inventory.compare(base, {}, {}, {})
    with pytest.raises(ValueError, match='Missing explicit retirement'):
        inventory.compare(base, {}, retirement, retirement)
    inventory.compare(base, {}, {}, retirement)


def test_alerts_detect_missing_application_and_reconciliation_error(tmp_path):
    promtool = shutil.which('promtool')
    if not promtool:
        if os.environ.get('CHECK_APPLICATIONSET') == '1':
            pytest.fail('promtool is required for the ApplicationSet CI check')
        pytest.skip('install promtool to exercise the alert rules')
    rule = inventory.read_yaml(ROOT / 'payload/platform/monitoring/argocd-rules.yaml')
    (tmp_path / 'rules.yaml').write_text(yaml.safe_dump(rule['spec']))
    (tmp_path / 'test.yaml').write_text(
        """
rule_files: [rules.yaml]
evaluation_interval: 1m
tests:
  - interval: 1m
    input_series:
      - series: 'argocd_expected_inventory_timestamp_seconds'
        values: '0+60x30'
      - series: 'argocd_expected_application{app_namespace="argocd",name="workloads"}'
        values: '1+0x30'
      - series: 'argocd_expected_application{app_namespace="argocd",name="argocd"}'
        values: '1+0x30'
      - series: >-
          argocd_app_info{namespace="argocd",name="workloads",health_status="Healthy"}
        values: '1+0x4 stale'
      - series: >-
          argocd_app_info{namespace="argocd",name="argocd",health_status="Healthy"}
        values: '1+0x30'
      - series: >-
          argocd_appset_info{namespace="argocd",name="apps",resource_update_status="ErrorOccurred"}
        values: '1+0x30'
      - series: >-
          argocd_appset_info{namespace="argocd",name="platform",
          resource_update_status="ApplicationSetUpToDate"}
        values: '1+0x30'
    alert_rule_test:
      - eval_time: 19m
        alertname: ArgoCDExpectedApplicationMissing
        exp_alerts: []
      - eval_time: 20m
        alertname: ArgoCDApplicationUnhealthy
        exp_alerts: []
      - eval_time: 20m
        alertname: ArgoCDExpectedApplicationMissing
        exp_alerts:
          - exp_labels: {app_namespace: argocd, name: workloads, severity: warning}
            exp_annotations:
              summary: An expected Argo CD Application is missing
              description: >-
                Git declares argocd/workloads, but the Argo CD application controller
                does not report it.
      - eval_time: 20m
        alertname: ArgoCDApplicationSetReconciliationError
        exp_alerts:
          - exp_labels:
              namespace: argocd
              name: apps
              resource_update_status: ErrorOccurred
              severity: warning
            exp_annotations:
              summary: An Argo CD ApplicationSet cannot reconcile
              description: ApplicationSet argocd/apps reports ErrorOccurred.
      - eval_time: 20m
        alertname: ArgoCDExpectedInventoryStale
        exp_alerts: []
  - interval: 1m
    alert_rule_test:
      - eval_time: 5m
        alertname: ArgoCDExpectedInventoryStale
        exp_alerts:
          - exp_labels: {severity: warning}
            exp_annotations:
              summary: The Argo CD expected inventory is unavailable or stale
              description: >-
                The inventory exporter could not read both Git repositories or could not be scraped.
"""
    )
    subprocess.run([promtool, 'test', 'rules', 'test.yaml'], cwd=tmp_path, check=True)
