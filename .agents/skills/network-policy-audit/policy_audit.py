#!/usr/bin/env python3
"""Review Hubble DROPPED or AUDIT verdicts against CiliumNetworkPolicy rules, and find
policies that can be consolidated.

    uv run python .agents/skills/network-policy-audit/policy_audit.py fetch --since 7d
    uv run python .agents/skills/network-policy-audit/policy_audit.py propose "$flows"
    uv run python .agents/skills/network-policy-audit/policy_audit.py consolidate

`fetch` reads Loki through a port-forward (default http://localhost:13100);
`propose` also accepts Hubble JSON lines. Both policy checks need a homelab-apps
checkout beside homelab or at HOMELAB_APPS. Suggestions require manual review.
"""

import argparse
import collections
import functools
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
PLATFORM_DIR = ROOT / 'payload/platform/security/network-policies'
APPS_REPO = Path(os.environ.get('HOMELAB_APPS') or ROOT.parent / 'homelab-apps').expanduser()
NS_LABEL = 'k8s:io.kubernetes.pod.namespace'
IDENT_LABELS = ('k8s:app.kubernetes.io/name', 'k8s:app', 'k8s:k8s-app', 'k8s:cnpg.io/podRole')
RESERVED = {
    1: 'host',
    2: 'world',
    3: 'unmanaged',
    4: 'health',
    5: 'init',
    6: 'remote-node',
    7: 'kube-apiserver',
    8: 'ingress',
    9: 'world',
    10: 'world',
}


@functools.cache
def cilium_identities():
    try:
        out = subprocess.run(
            ['kubectl', 'get', 'ciliumidentity', '-o', 'json'],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        return {
            int(item['metadata']['name']): [
                f'{k}={v}' for k, v in (item.get('security-labels') or {}).items()
            ]
            for item in json.loads(out)['items']
        }
    except subprocess.CalledProcessError, FileNotFoundError, KeyError, ValueError:
        print(
            'warning: could not read CiliumIdentity objects; check pod selectors', file=sys.stderr
        )
        return {}


def identity_labels(ident):
    """Labels of a numeric Cilium identity, from the CiliumIdentity objects (read once)."""
    if ident is None:
        return []
    if ident in RESERVED:
        return ['reserved:' + RESERVED[ident]]
    return cilium_identities().get(ident, [])


# ---------------------------------------------------------------- fetch


def fetch(args):
    seconds = {'h': 3600, 'd': 86400, 'm': 60}[args.since[-1]] * int(args.since[:-1])
    start = int(time.time() - seconds) * 10**9
    end = int(time.time()) * 10**9
    # Enforcing: each drop also arrives as its policy verdict (event type 5).
    query = f'{{job="hubble", verdict="{args.verdict}"}}'
    if args.verdict == 'DROPPED':
        query += ' |= `POLICY_DENIED` | json event="flow.event_type.type" | event != "5"'
    seen = 0
    while True:
        params = urllib.parse.urlencode(
            {'query': query, 'start': start, 'end': end, 'limit': 5000, 'direction': 'forward'}
        )
        with urllib.request.urlopen(f'{args.loki}/loki/api/v1/query_range?{params}') as resp:
            data = json.load(resp)
        entries = sorted(
            (int(ts), line) for stream in data['data']['result'] for ts, line in stream['values']
        )
        for _, line in entries:
            sys.stdout.write(line.rstrip('\n') + '\n')
        seen += len(entries)
        if len(entries) < 5000:
            break
        start = entries[-1][0] + 1
    print(f'{seen} {args.verdict} entries', file=sys.stderr)


# ---------------------------------------------------------------- flows


def load_flows(lines):
    for line in lines:
        if not line.strip():
            continue
        rec = json.loads(line)
        flow = rec.get('flow', rec)
        if flow.get('verdict') not in (None, 'AUDIT', 'DROPPED'):
            continue
        if flow.get('is_reply'):
            continue
        if 'is_reply' not in flow:
            # Exports written before is_reply joined the field mask: a packet
            # to an ephemeral port on a pod is the answer to a connection the
            # policy load re-evaluated, not a request.
            _, port = port_of(flow)
            if port and port >= 32768 and (flow.get('destination') or {}).get('namespace'):
                continue
        yield flow


def endpoint(ep):
    """(namespace, identifying label dict, reserved entities) of a flow endpoint."""
    labels = ep.get('labels') or identity_labels(ep.get('identity'))
    ns = ep.get('namespace')
    entities = [
        label.split(':', 1)[1]
        for label in labels
        if label.startswith('reserved:') and label != 'reserved:unknown'
    ]
    ident = {}
    for key in IDENT_LABELS:
        for label in labels:
            if label.startswith(key + '='):
                ident[key] = label.split('=', 1)[1]
                break
        if ident:
            break
    wl = (ep.get('workloads') or [{}])[0].get('name') or ep.get('pod_name') or ''
    return ns, ident, entities, wl


def port_of(flow):
    l4 = flow.get('l4') or {}
    for proto in ('TCP', 'UDP', 'SCTP'):
        if proto in l4:
            return proto, l4[proto].get('destination_port')
    if 'ICMPv4' in l4 or 'ICMPv6' in l4:
        return 'ICMP', None
    return None, None


def summarise(flows):
    """Group audited flows into (namespace, direction, peer, port) with counts."""
    groups = collections.Counter()
    for flow in flows:
        direction = flow.get('traffic_direction')
        src_ns, src_ident, src_ent, src_wl = endpoint(flow.get('source') or {})
        dst_ns, dst_ident, dst_ent, dst_wl = endpoint(flow.get('destination') or {})
        proto, port = port_of(flow)
        names = ','.join(flow.get('destination_names') or [])
        dst_ip = (flow.get('IP') or {}).get('destination', '')
        if direction == 'EGRESS' and src_ns:
            peer = (
                ('endpoint', dst_ns, tuple(sorted(dst_ident.items())))
                if dst_ns
                else ('entity', tuple(sorted(dst_ent)), names or dst_ip)
            )
            key = (src_ns, 'egress', src_wl, tuple(sorted(src_ident.items())), peer, proto, port)
        elif direction == 'INGRESS' and dst_ns:
            peer = (
                ('endpoint', src_ns, tuple(sorted(src_ident.items())))
                if src_ns
                else ('entity', tuple(sorted(src_ent)), '')
            )
            key = (dst_ns, 'ingress', dst_wl, tuple(sorted(dst_ident.items())), peer, proto, port)
        else:
            continue
        groups[key] += 1
    return groups


# ---------------------------------------------------------------- existing policies


def policy_files():
    platform = sorted(PLATFORM_DIR.glob('*.yaml'))
    apps = sorted(APPS_REPO.glob('*/networkpolicy.yaml'))
    if not platform:
        sys.exit(f'No platform policies in {PLATFORM_DIR}; run from a homelab checkout.')
    if not apps:
        sys.exit(f'No workload policies in {APPS_REPO}; set HOMELAB_APPS to the apps checkout.')
    return platform + apps


def load_policies():
    out = []
    for path in policy_files():
        with path.open(encoding='utf-8') as stream:
            for doc in yaml.safe_load_all(stream):
                if doc and doc.get('kind') == 'CiliumNetworkPolicy':
                    out.append(doc)
    return out


def matches_peer(rule, peer, direction):
    """Approximate L4 match. A name or CIDR needs manual review."""
    kind = peer[0]
    key = 'fromEndpoints' if direction == 'ingress' else 'toEndpoints'
    ekey = 'fromEntities' if direction == 'ingress' else 'toEntities'
    matched = False
    if kind == 'endpoint':
        ns, ident = peer[1], dict(peer[2])
        for sel in rule.get(key) or []:
            ml = sel.get('matchLabels') or {}
            if not ml and not sel.get('matchExpressions'):
                matched = True  # {} = same namespace, caller checks ns
            elif ml.get(NS_LABEL, ns) == ns and all(ml.get(k, v) == v for k, v in ident.items()):
                matched = True
            for ex in sel.get('matchExpressions') or []:
                if ex.get('key') == NS_LABEL and ex.get('operator') == 'Exists':
                    matched = True
    else:
        entities = set(peer[1])
        allowed = set(rule.get(ekey) or [])
        if (
            allowed & entities
            or 'all' in allowed
            or ('cluster' in allowed and entities & {'host', 'remote-node', 'health', 'init'})
        ):
            matched = True
        if 'world' in entities and (
            rule.get('toFQDNs') or rule.get('toCIDR') or rule.get('toCIDRSet')
        ):
            matched = None  # a name or CIDR rule exists; needs a human look
    return matched


def rule_allows(rule, peer, port, proto, direction):
    matched = matches_peer(rule, peer, direction)
    if not matched:
        return matched
    ports = rule.get('toPorts')
    if not ports:
        return matched
    for tp in ports:
        for p in tp.get('ports') or []:
            if str(p.get('port')) == str(port) and p.get('protocol', 'ANY') in ('ANY', proto):
                return matched
    return False


def already_allowed(policies, key):
    ns, direction, _, ident, peer, proto, port = key
    for pol in policies:
        if pol['metadata'].get('namespace') != ns:
            continue
        sel = (pol['spec'].get('endpointSelector') or {}).get('matchLabels') or {}
        if any(dict(ident).get('k8s:' + k) not in (None, v) for k, v in sel.items()):
            continue
        for rule in pol['spec'].get(direction) or []:
            if (
                peer[0] == 'endpoint'
                and peer[1] != ns
                and any(
                    not (s.get('matchLabels') or s.get('matchExpressions'))
                    for s in rule.get('fromEndpoints' if direction == 'ingress' else 'toEndpoints')
                    or []
                )
            ):
                continue
            verdict = rule_allows(rule, peer, port, proto, direction)
            if verdict:
                return pol['metadata']['name']
            if verdict is None:
                return pol['metadata']['name'] + ' (name or CIDR rule; check it)'
    return None


# ---------------------------------------------------------------- propose


def snippet(direction, peer, proto, port, ns):
    key = 'fromEndpoints' if direction == 'ingress' else 'toEndpoints'
    ekey = 'fromEntities' if direction == 'ingress' else 'toEntities'
    rule = {}
    if peer[0] == 'endpoint':
        labels = {NS_LABEL: peer[1]} if peer[1] != ns else {}
        labels.update(dict(peer[2]))
        rule[key] = [{'matchLabels': labels} if labels else {}]
    else:
        entities, names = list(peer[1]), peer[2]
        if 'world' in entities and names and not re.match(r'^[0-9.]+$', names):
            rule['toFQDNs'] = [{'matchName': n} for n in names.split(',')]
        else:
            rule[ekey] = entities
    if port:
        rule['toPorts'] = [{'ports': [{'port': str(port), 'protocol': proto}]}]
    return rule


def propose(args):
    policies = load_policies()
    with open(args.file, encoding='utf-8') as stream:
        groups = summarise(load_flows(stream))
    by_ns = collections.defaultdict(list)
    for key, count in sorted(groups.items(), key=lambda kv: -kv[1]):
        ns, direction, wl, ident, peer, proto, port = key
        allowed = already_allowed(policies, key)
        by_ns[(ns, direction)].append((count, wl, ident, peer, proto, port, allowed))
    platform = {p.stem for p in PLATFORM_DIR.glob('*.yaml')}
    for (ns, direction), rows in sorted(by_ns.items()):
        target = (
            PLATFORM_DIR / f'{ns}.yaml' if ns in platform else APPS_REPO / ns / 'networkpolicy.yaml'
        )
        print(f'\n## {ns} {direction}  ->  {target}')
        for count, wl, ident, peer, proto, port, allowed in rows:
            who = f'{wl or "?"}' + (
                f' ({", ".join(f"{k}={v}" for k, v in ident)})' if ident else ''
            )
            if peer[0] == 'endpoint':
                label = next(iter(dict(peer[2]).values()), '*')
                peer_desc = f'{peer[1]}/{label}'
            else:
                peer_desc = f'{",".join(peer[1]) or "unknown"} {peer[2]}'.strip()
            print(f'\n# {count}x {direction}: {who} <-> {peer_desc} {proto or ""} {port or ""}')
            if allowed:
                print(f"#   possible match in '{allowed}'; check selectors, replies and L7")
                continue
            print(f'#   {direction} selector: {dict(ident) or "{} (whole namespace)"}')
            if peer[0] == 'entity' and (
                not peer[1]
                or (
                    'world' in peer[1] and (not peer[2] or re.fullmatch(r'[0-9a-fA-F:.]+', peer[2]))
                )
            ):
                print('#   resolve the peer before proposing a rule; do not allow all of world')
                continue
            print(
                yaml.safe_dump(
                    [snippet(direction, peer, proto, port, ns)], sort_keys=False
                ).rstrip()
            )
    if not groups:
        print('no matching flows')


# ---------------------------------------------------------------- consolidate


def canon(obj):
    return json.dumps(obj, sort_keys=True)


def peer_of(rule, direction):
    keys = (
        ('fromEndpoints', 'fromEntities', 'fromCIDR', 'fromCIDRSet')
        if direction == 'ingress'
        else ('toEndpoints', 'toEntities', 'toCIDR', 'toCIDRSet', 'toFQDNs')
    )
    return canon({k: rule[k] for k in keys if k in rule})


def rule_findings(pol, direction, defaults):
    name = pol['metadata']['name']
    by_peer = collections.defaultdict(list)
    by_ports = collections.defaultdict(list)
    for i, rule in enumerate(pol['spec'].get(direction) or []):
        l7 = [entry.get('rules') for entry in rule.get('toPorts') or []]
        by_peer[(peer_of(rule, direction), canon(l7))].append(i)
        if 'toFQDNs' in rule:
            by_ports[canon(rule.get('toPorts'))].append(i)
        owner = defaults.get((direction, canon(rule)))
        if owner and pol['spec'].get('endpointSelector') != {}:
            yield f'{name} {direction} rule {i} is also in {owner}, which selects every pod'
    for (peer, _), idx in by_peer.items():
        if len(idx) > 1:
            yield f'{name} {direction}: rules {idx} share peer {peer}; compare ports'
    for ports, idx in by_ports.items():
        if len(idx) > 1:
            yield f'{name} {direction}: toFQDNs rules {idx} share ports {ports}'


def namespace_findings(policies):
    by_sel = collections.defaultdict(list)
    defaults = {}
    for pol in policies:
        selector = pol['spec'].get('endpointSelector')
        by_sel[canon(selector)].append(pol['metadata']['name'])
        if selector == {}:
            for direction in ('ingress', 'egress'):
                for rule in pol['spec'].get(direction) or []:
                    defaults[(direction, canon(rule))] = pol['metadata']['name']
    for sel, names in by_sel.items():
        if len(names) > 1 and sorted(names) != ['default-egress', 'default-ingress']:
            yield f'policies {names} select the same endpoints ({sel})'
    for pol in policies:
        for direction in ('ingress', 'egress'):
            yield from rule_findings(pol, direction, defaults)


def cluster_findings(policies, namespaces):
    peers = collections.defaultdict(set)
    for pol in policies:
        for rule in pol['spec'].get('ingress') or []:
            for sel in rule.get('fromEndpoints') or []:
                ml = sel.get('matchLabels') or {}
                if NS_LABEL in ml:
                    peers[canon(ml)].add(pol['metadata']['namespace'])
    for peer, nss in sorted(peers.items(), key=lambda kv: -len(kv[1])):
        if len(nss) >= 5:
            yield f'{peer} is admitted by {len(nss)} namespaces ({", ".join(sorted(nss))})'
    recurring = collections.defaultdict(set)
    for pol in policies:
        if pol['spec'].get('endpointSelector') != {}:
            continue
        for direction in ('ingress', 'egress'):
            for rule in pol['spec'].get(direction) or []:
                recurring[(direction, canon(rule))].add(pol['metadata']['namespace'])
    threshold = max(5, (len(namespaces) * 3) // 5)
    globals_ = [(d, r, nss) for (d, r), nss in recurring.items() if len(nss) >= threshold]
    if globals_:
        yield f'Rules in at least {threshold} namespaces: check scope against cluster-wide.yaml.'
        for direction, rule, nss in sorted(globals_, key=lambda x: -len(x[2])):
            missing = sorted(namespaces - nss)
            exceptions = f'; not in {", ".join(missing)}' if missing else ''
            snippet_yaml = yaml.safe_dump([json.loads(rule)], sort_keys=False)
            yield f'{direction}, {len(nss)} namespaces{exceptions}\n{snippet_yaml}'


def consolidate(_args):
    policies = load_policies()
    by_ns = collections.defaultdict(list)
    for pol in policies:
        by_ns[pol['metadata']['namespace']].append(pol)
    findings = []
    for ns, pols in sorted(by_ns.items()):
        findings.extend((ns, text) for text in namespace_findings(pols))
    findings.extend(('cluster', text) for text in cluster_findings(policies, set(by_ns)))
    if not findings:
        print('nothing to consolidate')
    for ns, text in findings:
        print(f'- [{ns}] {text}')
    print(f'\n{len(policies)} policies in {len(by_ns)} namespaces, {len(findings)} findings')


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest='cmd', required=True)
    f = sub.add_parser('fetch', help='print the AUDIT or DROPPED entries from Loki as JSON lines')
    f.add_argument('--since', default='7d', help='e.g. 7d, 12h, 30m')
    f.add_argument('--verdict', default='DROPPED', choices=('AUDIT', 'DROPPED'))
    f.add_argument('--loki', default='http://localhost:13100')
    f.set_defaults(func=fetch)
    p = sub.add_parser('propose', help='review flows grouped by policy file')
    p.add_argument('file', help='JSON lines from fetch, or from hubble observe -o json')
    p.set_defaults(func=propose)
    c = sub.add_parser('consolidate', help='policies and rules that could be merged')
    c.set_defaults(func=consolidate)
    args = ap.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
