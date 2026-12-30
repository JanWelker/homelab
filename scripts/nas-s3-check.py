"""Render disposable Jobs for the NAS upload paths, without taking snapshots.

The operator runs these from the deployment host; see docs/operations/backups.md#nas-buckets.
"""

import sys
from pathlib import Path

import yaml

BACKUP = Path(__file__).resolve().parents[1] / 'payload/platform/backup'
WRITERS = ('etcd', 'openbao', 'velero')
PROBE = r"""
set -eu
if [ -n "${AWS_SHARED_CREDENTIALS_FILE:-}" ]; then
    test -s "$AWS_SHARED_CREDENTIALS_FILE"
else
    : "${AWS_ACCESS_KEY_ID:?missing key ID}" "${AWS_SECRET_ACCESS_KEY:?missing secret}"
fi
case "$S3_ENDPOINT" in https://*) ;; *) echo "Expected HTTPS" >&2; exit 1 ;; esac
export AWS_CONFIG_FILE=/tmp/aws-config
printf '[default]\ns3 =\n    addressing_style = path\n    multipart_threshold = 8MB\n' \
    > "$AWS_CONFIG_FILE"
s3() { aws --endpoint-url "$S3_ENDPOINT" "$@"; }

s3 s3api head-bucket --bucket "$BUCKET" >/dev/null
for other in $OTHERS; do
    if s3 s3api list-objects-v2 --bucket "$other" --max-keys 1 --no-paginate \
        >/dev/null 2>/tmp/denial; then
        echo "Unexpected list access to $other" >&2
        exit 1
    fi
    grep -Eq '[(](AccessDenied|403|Forbidden)[)]' /tmp/denial || {
        echo "Could not confirm denial for $other" >&2
        exit 1
    }
done

key="preflight/$POD_UID"
uri="s3://$BUCKET/$key"
dd if=/dev/urandom of=/tmp/source bs=1048576 count=16
expected=$(sha256sum </tmp/source)
s3 s3 cp /tmp/source "$uri" --only-show-errors
trap 's3 s3 rm "$uri" --only-show-errors' EXIT
s3 s3 cp "$uri" /tmp/result --only-show-errors
actual=$(sha256sum </tmp/result)
[ "$expected" = "$actual" ] || { echo "Download differs" >&2; exit 1; }
count() {
    s3 s3api list-objects-v2 --bucket "$BUCKET" --prefix "$key" --no-paginate \
        --query KeyCount --output text
}
before=$(count)
[ "$before" = 1 ]
s3 s3 rm "$uri" --only-show-errors
trap - EXIT
after=$(count)
[ "$after" = 0 ]
echo "$BUCKET: multipart round trip, listing, deletion and isolation passed"
"""


def probe(source):
    """Reuse the pinned uploader and network placement, never host mounts or API tokens."""
    cronjob = 'etcd-backup' if source == 'etcd' else 'openbao-snapshot'
    docs = yaml.safe_load_all((BACKUP / f'{cronjob}.yaml').read_text())
    cron = next(obj for obj in docs if obj['kind'] == 'CronJob')
    template = cron['spec']['jobTemplate']['spec']['template']
    spec = template['spec']
    upload = next(c for c in spec['containers'] if c['name'] == 'upload')
    container = {
        'name': 'check',
        'image': upload['image'],
        'resources': upload['resources'],
        'securityContext': upload['securityContext'],
        'command': ['/bin/sh', '-c', PROBE],
        'envFrom': [{'configMapRef': {'name': 'nas-s3'}}],
        'env': [
            {'name': 'HOME', 'value': '/tmp'},
            {'name': 'POD_UID', 'valueFrom': {'fieldRef': {'fieldPath': 'metadata.uid'}}},
            {'name': 'BUCKET', 'value': f'backup-{source}'},
            {'name': 'OTHERS', 'value': ' '.join(f'backup-{w}' for w in WRITERS if w != source)},
        ],
        'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'}],
    }
    network = ('hostNetwork', 'dnsPolicy', 'nodeSelector', 'tolerations')
    pod = {
        **{key: spec[key] for key in network if key in spec},
        'priorityClassName': spec['priorityClassName'],
        'restartPolicy': 'Never',
        'automountServiceAccountToken': False,
        'securityContext': {
            'runAsNonRoot': True,
            'runAsUser': 100,
            'runAsGroup': 1000,
            'seccompProfile': {'type': 'RuntimeDefault'},
        },
        'volumes': [{'name': 'tmp', 'emptyDir': {'sizeLimit': '64Mi'}}],
        'containers': [container],
    }
    if source == 'velero':
        # Match Velero's Cilium identity without mounting its API token.
        pod['serviceAccountName'] = 'velero-server'
        pod['volumes'].append({'name': 'aws', 'secret': {'secretName': 'nas-velero'}})
        container['volumeMounts'].append({'name': 'aws', 'mountPath': '/aws', 'readOnly': True})
        container['env'].append({'name': 'AWS_SHARED_CREDENTIALS_FILE', 'value': '/aws/cloud'})
        metadata = {}
    else:
        container['envFrom'].append({'secretRef': {'name': f'nas-{source}'}})
        metadata = template.get('metadata', {})
    return {
        'apiVersion': 'batch/v1',
        'kind': 'Job',
        'metadata': {'namespace': 'backup', 'generateName': f'nas-check-{source}-'},
        'spec': {
            'backoffLimit': 0,
            'activeDeadlineSeconds': 300,
            'ttlSecondsAfterFinished': 3600,
            'template': {'metadata': metadata, 'spec': pod},
        },
    }


if __name__ == '__main__':
    yaml.safe_dump_all([probe(w) for w in WRITERS], sys.stdout, sort_keys=False)
