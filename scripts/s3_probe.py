"""Shared disposable S3 probe for backup storage and empty database buckets."""

from pathlib import Path

import yaml

BACKUP = Path(__file__).resolve().parents[1] / 'payload/platform/backup'
PROBE = r"""
set -efu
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
check_empty() {
    [ "${REQUIRE_EMPTY:-}" = true ] || return 0
    objects=$(s3 s3api list-objects-v2 --bucket "$BUCKET" --max-keys 1 --no-paginate \
        --query KeyCount --output text)
    uploads=$(s3 s3api list-multipart-uploads --bucket "$BUCKET" --no-paginate \
        --query 'length(Uploads || `[]`)' --output text)
    [ "$objects" = 0 ] && [ "$uploads" = 0 ] || {
        echo "Expected an empty bucket with no multipart uploads" >&2
        exit 1
    }
}

s3 s3api head-bucket --bucket "$BUCKET" >/dev/null
denial='[(](AccessDenied|403|Forbidden)[)]'
if [ "${REQUIRE_EMPTY:-}" = true ]; then
    owner=$(s3 s3api list-buckets --no-paginate --query Owner.ID --output text)
    [ "$owner" = "${EXPECTED_OWNER:?missing expected owner}" ] || {
        echo "Unexpected RGW signing identity" >&2; exit 1
    }
    unversioned=$(s3 s3api get-bucket-versioning --bucket "$BUCKET" \
        --query 'Status == `null`' --output json)
    [ "$unversioned" = true ] || { echo "Expected an unversioned bucket" >&2; exit 1; }
    denial='[(]AccessDenied[)] when calling the ListObjectsV2 operation'
fi
check_empty
for other in $OTHERS; do
    if s3 s3api list-objects-v2 --bucket "$other" --max-keys 1 --no-paginate \
        >/dev/null 2>/tmp/denial; then
        echo "Unexpected list access to $other" >&2
        exit 1
    fi
    grep -Eq "$denial" /tmp/denial || {
        echo "Could not confirm denial for $other" >&2
        exit 1
    }
done

key="preflight/$POD_UID"
uri="s3://$BUCKET/$key"
dd if=/dev/urandom of=/tmp/source bs=1048576 count=16
expected=$(sha256sum </tmp/source)
# A lost response can leave a committed object even when the CLI reports failure.
trap 's3 s3 rm "$uri" --only-show-errors' EXIT
s3 s3 cp /tmp/source "$uri" --only-show-errors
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
check_empty
echo "$BUCKET: multipart round trip, listing, deletion and cross-bucket list denials passed"
"""


def uploader_template(cronjob):
    docs = yaml.safe_load_all((BACKUP / f'{cronjob}.yaml').read_text())
    cron = next(obj for obj in docs if obj['kind'] == 'CronJob')
    return cron['spec']['jobTemplate']['spec']['template']


def probe_job(template, namespace, name, bucket, others):
    """Reuse the pinned AWS CLI and limits. Callers supply identity and network placement."""
    spec = template['spec']
    upload = next(c for c in spec['containers'] if c['name'] == 'upload')
    container = {
        'name': 'check',
        'image': upload['image'],
        'resources': upload['resources'],
        'securityContext': upload['securityContext'],
        'command': ['/bin/sh', '-c', PROBE],
        'env': [
            {'name': 'HOME', 'value': '/tmp'},
            {'name': 'POD_UID', 'valueFrom': {'fieldRef': {'fieldPath': 'metadata.uid'}}},
            {'name': 'BUCKET', 'value': bucket},
            {'name': 'OTHERS', 'value': ' '.join(others)},
        ],
        'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'}],
    }
    pod = {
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
        'metadata': {'namespace': namespace, 'generateName': f'{name}-'},
        'spec': {
            'backoffLimit': 0,
            'activeDeadlineSeconds': 300,
            'ttlSecondsAfterFinished': 3600,
            'template': {'metadata': {}, 'spec': pod},
        },
    }
