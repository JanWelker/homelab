"""Render disposable Jobs for the two NAS upload paths, without taking snapshots.

The operator runs these from the deployment host; see docs/operations/backups.md#nas-buckets.
"""

import sys
from pathlib import Path

import yaml

BACKUP = Path(__file__).resolve().parents[1] / 'payload/platform/backup'
PROBE = r"""
set -eu
: "${AWS_ACCESS_KEY_ID:?missing key ID}" "${AWS_SECRET_ACCESS_KEY:?missing secret}"
case "$S3_ENDPOINT" in https://*) ;; *) echo "Expected HTTPS" >&2; exit 1 ;; esac
export AWS_CONFIG_FILE=/tmp/aws-config
printf '[default]\ns3 =\n    addressing_style = path\n    multipart_threshold = 8MB\n' \
    > "$AWS_CONFIG_FILE"
s3() { aws --endpoint-url "$S3_ENDPOINT" "$@"; }

s3 s3api head-bucket --bucket "$BUCKET" >/dev/null
if s3 s3api list-objects-v2 --bucket "$OTHER" --max-keys 1 --no-paginate \
    >/dev/null 2>/tmp/denial; then
    echo "Unexpected list access to $OTHER" >&2
    exit 1
fi
grep -Eq '[(](AccessDenied|403|Forbidden)[)]' /tmp/denial || {
    echo "Could not confirm denial for $OTHER" >&2
    exit 1
}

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


def probe(source, other, cronjob):
    """Reuse the pinned uploader and network placement, never host mounts or API tokens."""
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
        'envFrom': [{'configMapRef': {'name': 'nas-s3'}}, {'secretRef': {'name': f'nas-{source}'}}],
        'env': [
            {'name': 'HOME', 'value': '/tmp'},
            {'name': 'POD_UID', 'valueFrom': {'fieldRef': {'fieldPath': 'metadata.uid'}}},
            {'name': 'BUCKET', 'value': f'backup-{source}'},
            {'name': 'OTHER', 'value': f'backup-{other}'},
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
    return {
        'apiVersion': 'batch/v1',
        'kind': 'Job',
        'metadata': {'namespace': 'backup', 'generateName': f'nas-check-{source}-'},
        'spec': {
            'backoffLimit': 0,
            'activeDeadlineSeconds': 300,
            'ttlSecondsAfterFinished': 3600,
            'template': {'metadata': template.get('metadata', {}), 'spec': pod},
        },
    }


if __name__ == '__main__':
    jobs = [probe('etcd', 'openbao', 'etcd-backup'), probe('openbao', 'etcd', 'openbao-snapshot')]
    yaml.safe_dump_all(jobs, sys.stdout, sort_keys=False)
