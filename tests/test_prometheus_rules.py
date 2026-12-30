"""Exercise the shipped PrometheusRule groups with promtool on PATH."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize('component', ['trivy-operator', 'cilium', 'velero'])
def test_alert_rules(component, tmp_path):
    promtool = shutil.which('promtool')
    if not promtool:
        pytest.skip('promtool is required for Prometheus rule tests')

    folder = ROOT / 'payload' / 'platform' / component
    if component == 'velero':
        app = yaml.safe_load((folder / 'application.yaml').read_text())
        values = app['spec']['source']['helm']['valuesObject']
        rules = values['metrics']['prometheusRule']['spec']
        spec = {'groups': [{'name': 'velero', 'rules': rules}]}
    else:
        spec = yaml.safe_load((folder / 'prometheusrule.yaml').read_text())['spec']
    (tmp_path / 'rules.yaml').write_text(yaml.safe_dump(spec))
    fixture = ROOT / 'tests' / 'prometheus' / f'{component}.yaml'
    test_file = tmp_path / fixture.name
    test_file.write_text(fixture.read_text())
    result = subprocess.run(
        [promtool, 'test', 'rules', str(test_file)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
