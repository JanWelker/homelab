#!/usr/bin/env python3
"""Check Prometheus CPU and memory placement under each single-worker loss."""

import argparse
import json
import re
import subprocess
from collections import defaultdict
from decimal import Decimal
from math import ceil
from pathlib import Path
from typing import NamedTuple

import yaml

INVENTORY = Path(__file__).resolve().parents[1] / 'ansible/inventory.yaml'
# Project at the kubectl output boundary: no raw pod JSON, env, volumes or annotations.
MAP = r'{{define "map"}}{ {{range $k,$v := .}}{{printf "%q: %q, " $k $v}}{{end}}}{{end}}'
NODES = (
    MAP
    + r"""
{{range .items}}
- name: {{printf "%q" .metadata.name}}
  labels: {{template "map" .metadata.labels}}
  allocatable: {{template "map" .status.allocatable}}
  cordoned: {{if .spec.unschedulable}}true{{else}}false{{end}}
  ready: {{range .status.conditions}}{{if eq .type "Ready"}}{{eq .status "True"}}{{end}}{{end}}
  taints: [{{range .spec.taints}}
    {key: {{printf "%q" .key}}, effect: {{printf "%q" .effect}},
     value: {{if .value}}{{printf "%q" .value}}{{else}}""{{end}}},{{end}}]
{{end}}
"""
)
PODS = (
    MAP
    + r"""
{{define "containers"}}[{{range .}}
    {name: {{printf "%q" .name}}, requests: {{template "map" .resources.requests}},
     sidecar: {{if eq .restartPolicy "Always"}}true{{else}}false{{end}}},{{end}}]{{end}}
{{define "status"}}{{range .}}
    {name: {{printf "%q" .name}}, requests: {{template "map" .resources.requests}},
     allocated: {{template "map" .allocatedResources}}},{{end}}{{end}}
{{range .items}}
- node: {{if .spec.nodeName}}{{printf "%q" .spec.nodeName}}{{else}}""{{end}}
  phase: {{if .status.phase}}{{printf "%q" .status.phase}}{{else}}""{{end}}
  target: {{if and (eq .metadata.namespace "monitoring") .metadata.labels
    (eq (index .metadata.labels "operator.prometheus.io/name") "kube-prometheus-stack-prometheus")
    }}true{{else}}false{{end}}
  fixed: [{{range .metadata.ownerReferences}}{{if eq .kind "DaemonSet"}}"DaemonSet",{{end}}{{end}}
    {{with .metadata.annotations}}
      {{if index . "kubernetes.io/config.mirror"}}"static pod",{{end}}{{end}}
    {{if and (eq .metadata.namespace "rook-ceph") .metadata.labels
      (eq (index .metadata.labels "app") "rook-ceph-osd")}}"OSD",{{end}}
    {{range .spec.volumes}}{{if .hostPath}}"hostPath",{{end}}{{end}}]
  containers: {{template "containers" .spec.containers}}
  init: {{template "containers" .spec.initContainers}}
  observed: [{{template "status" .status.containerStatuses}}
    {{template "status" .status.initContainerStatuses}}]
  requests: {{template "map" .spec.resources.requests}}
  allocated: {{template "map" .status.allocatedResources}}
  actuated: {{template "map" .status.resources.requests}}
  overhead: {{template "map" .spec.overhead}}
  selector: {{template "map" .spec.nodeSelector}}
  tolerations: [{{range .spec.tolerations}}
    {key: {{if .key}}{{printf "%q" .key}}{{else}}""{{end}},
     operator: {{if .operator}}{{printf "%q" .operator}}{{else}}"Equal"{{end}},
     value: {{if .value}}{{printf "%q" .value}}{{else}}""{{end}},
     effect: {{if .effect}}{{printf "%q" .effect}}{{else}}""{{end}}},{{end}}]
  review: [{{with .spec.affinity}}
    {{if or .nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution
      .podAffinity.requiredDuringSchedulingIgnoredDuringExecution
      .podAntiAffinity.requiredDuringSchedulingIgnoredDuringExecution}}"required affinity",{{end}}
    {{end}}
    {{range .spec.topologySpreadConstraints}}
      {{if eq .whenUnsatisfiable "DoNotSchedule"}}"hard topology spread",{{end}}{{end}}
    {{range .spec.volumes}}
      {{if or .persistentVolumeClaim .ephemeral .csi}}"volume topology/attachment",{{end}}{{end}}
    {{if and .spec.schedulerName (ne .spec.schedulerName "default-scheduler")}}
      "custom scheduler",{{end}}]
{{end}}
"""
)

SCALE = {
    '': 1,
    'n': Decimal('1e-9'),
    'u': Decimal('1e-6'),
    'm': Decimal('1e-3'),
    'k': 10**3,
    'M': 10**6,
    'G': 10**9,
    'T': 10**12,
    'P': 10**15,
    'E': 10**18,
    **{suffix: 1024**power for power, suffix in enumerate(('Ki', 'Mi', 'Gi', 'Ti', 'Pi', 'Ei'), 1)},
}


class Resources(NamedTuple):
    cpu: Decimal = Decimal(0)
    memory: Decimal = Decimal(0)

    def __add__(self, other):
        return Resources(self.cpu + other.cpu, self.memory + other.memory)

    def __sub__(self, other):
        return Resources(self.cpu - other.cpu, self.memory - other.memory)

    def peak(self, other):
        return Resources(max(self.cpu, other.cpu), max(self.memory, other.memory))

    def display(self):
        return f'{self.cpu:.0f}m/{self.memory / 2**20:.1f}Mi'


def quantity(value):
    match = re.fullmatch(r'([+-]?(?:\d+(?:\.\d*)?|\.\d+))([a-zA-Z]*|[eE][+-]?\d+)', value)
    if not match:
        raise ValueError(f'invalid resource quantity: {value!r}')
    number, suffix = match.groups()
    if suffix in SCALE:
        return Decimal(number) * SCALE[suffix]
    if len(suffix) > 1 and suffix[0] in 'eE':
        return Decimal(number).scaleb(int(suffix[1:]))
    raise ValueError(f'invalid resource quantity: {value!r}')


def resources(requests):
    return Resources(
        quantity(requests.get('cpu', '0')) * 1000, quantity(requests.get('memory', '0'))
    )


def pod_requests(pod, *, resident=False):
    observed = {status['name']: status for status in pod['observed']} if resident else {}

    def request(container):
        status = observed.get(container['name'], {})
        return (
            resources(container['requests'])
            .peak(resources(status.get('requests', {})))
            .peak(resources(status.get('allocated', {})))
        )

    sidecars = peak_init = Resources()
    for container in pod['init']:
        needed = request(container)
        if container['sidecar']:
            sidecars += needed
            needed = Resources()
        peak_init = peak_init.peak(sidecars + needed)
    steady = sum(map(request, pod['containers']), sidecars)
    total = steady.peak(peak_init)
    pod_level = pod['requests']
    override = resources(pod_level)
    total = Resources(
        override.cpu if 'cpu' in pod_level else total.cpu,
        override.memory if 'memory' in pod_level else total.memory,
    ) + resources(pod['overhead'])
    if resident and pod_level:
        # Kubelet's pod-level status requests already include overhead.
        total = total.peak(resources(pod['allocated'])).peak(resources(pod['actuated']))
    return Resources(Decimal(ceil(total.cpu)), Decimal(ceil(total.memory)))


def tolerates(taint, tolerations):
    return any(
        (not tol['effect'] or tol['effect'] == taint['effect'])
        and (tol['key'] == taint['key'] or (not tol['key'] and tol['operator'] == 'Exists'))
        and (
            tol['operator'] == 'Exists'
            or (tol['operator'] == 'Equal' and tol['value'] == taint.get('value', ''))
        )
        for tol in tolerations
    )


def blockers(node, pod, resident_count, stays):
    reasons = []
    if not node['ready']:
        reasons.append('NotReady')
    if node['cordoned']:
        reasons.append('cordoned')
    if not stays and resident_count >= int(node['allocatable']['pods']):
        reasons.append('no pod slot')
    if not stays and any(node['labels'].get(k) != v for k, v in pod['selector'].items()):
        reasons.append('nodeSelector')
    for taint in node['taints']:
        if (not stays or taint['effect'] == 'NoExecute') and not tolerates(
            taint, pod['tolerations']
        ):
            reasons.append(f'{taint["effect"]}:{taint["key"]}')
    return reasons


def report(snapshot, workers):
    nodes = {node['name']: node for node in snapshot['nodes']}
    pods = [pod for pod in snapshot['pods'] if pod['phase'] not in ('Failed', 'Succeeded')]
    targets = [pod for pod in pods if pod['target']]
    if len(targets) != 1:
        raise ValueError(f'expected one active Prometheus pod, found {len(targets)}')
    target = targets[0]
    needed = pod_requests(target)
    current, fixed, movable = (defaultdict(Resources) for _ in range(3))
    slots = defaultdict(int)
    for pod in pods:
        node = pod['node']
        if node not in nodes:
            continue
        booked = pod_requests(pod, resident=True)
        current[node] += booked
        slots[node] += 1
        if pod['target']:
            continue
        if pod['fixed']:
            fixed[node] += booked
        else:
            movable[node] += booked

    available = sorted(workers & nodes.keys())
    missing = ', '.join(sorted(workers - nodes.keys())) or 'none'
    lines = [
        f'Missing inventory workers: {missing}',
        f'Prometheus: {target["node"] or "unbound"}; full request {needed.display()} (CPU/memory)',
        'Worker | current free | free with known immovable only | node flags',
    ]
    for name in available:
        node = nodes[name]
        allocatable = resources(node['allocatable'])
        reasons = blockers(node, target, slots[name], name == target['node'])
        lines.append(
            f'{name} | {(allocatable - current[name]).display()} | '
            f'{(allocatable - fixed[name]).display()} | {", ".join(reasons) or "-"}'
        )

    for lost in available:
        lines.append(f'\nLose {lost}: other displaced requests {movable[lost].display()}')
        candidates = [name for name in available if name != lost]
        if not candidates:
            lines.append('  no surviving inventory worker')
        for name in candidates:
            node = nodes[name]
            allocatable = resources(node['allocatable'])
            stays = name == target['node']
            actual = allocatable - current[name] - (Resources() if stays else needed)
            ceiling = allocatable - fixed[name] - needed
            reasons = blockers(node, target, slots[name], stays)
            if min(actual) < 0:
                reasons.append('current requests exceed capacity')
            if min(ceiling) < 0:
                reasons.append('short even with immovable only')
            lines.append(
                f'  {name} ({"stays" if stays else "moves"}): '
                f'{actual.display()} current / {ceiling.display()} immovable-only; '
                f'{", ".join(reasons) or "no checked blocker"}'
            )

    manual = ', '.join(sorted(set(target['review']))) or 'see limitations'
    lines.append(f'\nReview on moves: {manual}')
    lines.append(
        'Margins precede displaced/unbound workload placement. Immovable-only frees all but '
        'DaemonSets, static pods, OSDs and hostPath pods; reclaim nothing without a plan. '
        'Check storage, priorities/preemption, affinity, extended resources and scheduler events.'
    )
    return '\n'.join(lines)


def collect(context):
    def get(kind, template, *args):
        command = [
            'kubectl',
            '--context',
            context,
            '--request-timeout=15s',
            'get',
            kind,
            *args,
            '-o',
            f'go-template={template}',
        ]
        return yaml.safe_load(subprocess.check_output(command, text=True)) or []

    return {'nodes': get('nodes', NODES), 'pods': get('pods', PODS, '-A')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--context', help='read-only kubectl context')
    source.add_argument('--snapshot', type=Path, help='replay a saved scheduling snapshot')
    parser.add_argument('--save-snapshot', type=Path, help='write projected scheduling fields only')
    parser.add_argument('--inventory', type=Path, default=INVENTORY)
    args = parser.parse_args()
    if args.save_snapshot and not args.context:
        parser.error('--save-snapshot requires --context')
    try:
        inventory = yaml.safe_load(args.inventory.read_text())
        workers = inventory['all']['children']['k8s_nodes']['children']['workers']['hosts']
        snapshot = collect(args.context) if args.context else json.loads(args.snapshot.read_text())
        if args.save_snapshot:
            with args.save_snapshot.open('x') as stream:
                json.dump(snapshot, stream, indent=2)
        print(report(snapshot, set(workers)))
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.CalledProcessError,
        yaml.YAMLError,
    ) as err:
        parser.exit(1, f'{parser.prog}: cannot assess placement: {err}\n')


if __name__ == '__main__':
    main()
