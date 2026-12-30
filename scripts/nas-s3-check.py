"""Render disposable Jobs for the NAS upload paths, without taking snapshots.

The operator runs these from the deployment host; see docs/operations/backups.md#nas-buckets.
"""

import sys

import yaml
from s3_probe import probe_job, uploader_template

WRITERS = ('etcd', 'openbao', 'velero')


def probe(source):
    """Reuse the uploader's network placement, never host mounts or API tokens."""
    cronjob = 'etcd-backup' if source == 'etcd' else 'openbao-snapshot'
    template = uploader_template(cronjob)
    others = [f'backup-{w}' for w in WRITERS if w != source]
    job = probe_job(template, 'backup', f'nas-check-{source}', f'backup-{source}', others)
    target = job['spec']['template']
    pod = target['spec']
    network = ('hostNetwork', 'dnsPolicy', 'nodeSelector', 'tolerations')
    pod.update({k: template['spec'][k] for k in network if k in template['spec']})
    [container] = pod['containers']
    container['envFrom'] = [{'configMapRef': {'name': 'nas-s3'}}]
    if source == 'velero':
        # Match Velero's Cilium identity without mounting its API token.
        pod['serviceAccountName'] = 'velero-server'
        pod['volumes'].append({'name': 'aws', 'secret': {'secretName': 'nas-velero'}})
        container['volumeMounts'].append({'name': 'aws', 'mountPath': '/aws', 'readOnly': True})
        container['env'].append({'name': 'AWS_SHARED_CREDENTIALS_FILE', 'value': '/aws/cloud'})
    else:
        container['envFrom'].append({'secretRef': {'name': f'nas-{source}'}})
        target['metadata'] = template.get('metadata', {})
    return job


if __name__ == '__main__':
    yaml.safe_dump_all([probe(w) for w in WRITERS], sys.stdout, sort_keys=False)
