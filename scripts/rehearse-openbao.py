"""Restore a NAS snapshot under its seal key in a disposable Apple container."""

import argparse
import getpass
import hashlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import uuid
import warnings
from pathlib import Path

import yaml

BACKUP = Path(__file__).resolve().parents[1] / 'payload/platform/backup'

# Executed only inside the networkless VM. Neither the temporary root token
# nor the seal key need to leave it.
REHEARSE = r"""
set -eu
stty -echo
umask 077
export HOME=/tmp BAO_ADDR=http://127.0.0.1:8200 BAO_DISABLE_REDIRECTS=true
cd /tmp
mkdir raft
echo "Enter the seal key, the one line of openbao-seal.key, at the hidden prompt."
IFS= read -r key
# Encoded as entered; OpenBao refuses one that ends in a newline.
printf '%s' "$key" | tr -d '[:space:]' > seal.key
unset key
cat > server.hcl <<'EOF'
disable_mlock = true
api_addr = "http://127.0.0.1:8200"
cluster_addr = "https://127.0.0.1:8201"
listener "tcp" {
  address = "127.0.0.1:8200"
  cluster_address = "127.0.0.1:8201"
  tls_disable = true
}
storage "raft" {
  path = "/tmp/raft"
  node_id = "rehearsal"
}
seal "static" {
  current_key_id = "key1"
  current_key = "file:///tmp/seal.key"
}
EOF
start() {
    bao server -config=server.hcl >server.log 2>&1 &
    pid=$!
}
field() {
    # -field omits cluster_id and is_self. Sealed servers still report JSON.
    bao status -format=json 2>/dev/null |
        awk -v key="\"$1\":" '$1 == key { gsub(/[",]/, "", $2); print $2 }'
}
await() {
    for _ in $(seq 60); do
        kill -0 "$pid" 2>/dev/null || { tail -n 1 server.log >&2; exit 1; }
        if value=$(field "$1") && [ "$value" = "$2" ]; then return; fi
        sleep 1
    done
    echo "${3:-Timed out waiting for $1=$2}" >&2
    exit 1
}
start
await initialized false
init=$(bao operator init -recovery-shares=1 -recovery-threshold=1)
await is_self true
before=$(field cluster_id)
[ -n "$before" ]
token=$(printf '%s\n' "$init" | awk '/^Initial Root Token:/ {print $4}')
unset init
BAO_TOKEN="$token" bao operator raft snapshot restore -force /openbao/file/backup.snap
unset token

# Restart, so that the key alone has to open what the snapshot put on disk.
kill "$pid"
wait "$pid" || :
start
await initialized true
await is_self true "Still sealed: this key does not open the snapshot, or it predates the seal key"
after=$(field cluster_id)
[ -n "$after" ] && [ "$after" != "$before" ] || exit 1
echo "OpenBao scratch restore OK: restored cluster unsealed itself and is active"
"""


def image():
    docs = yaml.safe_load_all((BACKUP / 'openbao-snapshot.yaml').read_text())
    cron = next(obj for obj in docs if obj['kind'] == 'CronJob')
    pod = cron['spec']['jobTemplate']['spec']['template']['spec']
    ref = next(c['image'] for c in pod['initContainers'] if c['name'] == 'snapshot')
    if not re.fullmatch(r'quay\.io/openbao/openbao:[^@]+@sha256:[0-9a-f]{64}', ref):
        raise ValueError('Expected the digest-pinned OpenBao image')
    return 'quay.io/openbao/openbao@' + ref.split('@')[1]


def download(key, path):
    config = next(yaml.safe_load_all((BACKUP / 'nas-credentials.yaml').read_text()))['data']
    endpoint = config['S3_ENDPOINT']
    if not endpoint.startswith('https://'):
        raise ValueError('Expected HTTPS')
    aws = path.parent / 'config'
    aws.write_text('[default]\ns3 =\n    addressing_style = path\n')
    print(f'Downloading s3://backup-openbao/{key} from {endpoint}')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        access = getpass.getpass('TrueNAS S3 access key ID for backup-openbao: ')
        secret = getpass.getpass('TrueNAS S3 secret access key: ')
    if not access or not secret:
        raise ValueError('Both S3 credentials are required')
    subprocess.run(
        [
            'aws',
            '--endpoint-url',
            endpoint,
            '--region',
            config['AWS_DEFAULT_REGION'],
            's3api',
            'get-object',
            '--bucket',
            'backup-openbao',
            '--key',
            key,
            str(path),
        ],
        env={
            'PATH': os.environ['PATH'],
            'HOME': str(path.parent),
            'AWS_CONFIG_FILE': str(aws),
            'AWS_EC2_METADATA_DISABLED': 'true',
            'AWS_ACCESS_KEY_ID': access,
            'AWS_SECRET_ACCESS_KEY': secret,
        },
        stdout=subprocess.DEVNULL,
        check=True,
    )
    aws.unlink()


def run_container(root, ref):
    # A disconnected terminal can leave an attached VM running. Bound the
    # guest's lifetime even if the Mac's CLI never gets to clean up.
    name = f'openbao-rehearsal-{uuid.uuid4().hex}'
    try:
        subprocess.run(
            [
                'container',
                'run',
                '--name',
                name,
                '--rm',
                '-it',
                '--network',
                'none',
                '--read-only',
                '--user',
                f'{os.getuid()}:{os.getgid()}',
                '--mount',
                'type=tmpfs,target=/tmp,mode=1777',
                '-v',
                f'{root}:/openbao/file:ro',
                '--entrypoint',
                '/usr/bin/timeout',
                ref,
                '-s',
                'KILL',
                '900',
                '/bin/sh',
                '-c',
                REHEARSE,
            ],
            check=True,
        )
    except KeyboardInterrupt, subprocess.CalledProcessError:
        print(f'Cleaning up {name}', file=sys.stderr)
        subprocess.run(
            ['container', 'delete', '--force', name],
            check=False,
            timeout=20,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        raise


def rehearse(key, sha256):
    if not re.fullmatch(r'openbao-[0-9]{8}T[0-9]{6}Z\.snap', key):
        raise ValueError('Expected a timestamped OpenBao snapshot name')
    if not re.fullmatch('[0-9a-f]{64}', sha256):
        raise ValueError('Expected the upload log SHA-256')
    ref = image()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        path = root / 'backup.snap'
        download(key, path)
        with path.open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != sha256:
                raise ValueError('Snapshot differs from the upload log')
        print('SHA-256 OK. Starting isolated OpenBao (15 minute limit).', flush=True)
        run_container(root, ref)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('key', help='object name from the successful upload Job')
    parser.add_argument('sha256', help='source SHA-256 from the same Job')
    args = parser.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        parser.error('Use a private interactive terminal')
    os.umask(0o077)
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, signal.default_int_handler)
    try:
        rehearse(args.key, args.sha256)
    except KeyboardInterrupt:
        sys.exit('Rehearsal interrupted')
    except subprocess.CalledProcessError as error:
        sys.exit(f'Rehearsal failed: {error.cmd[0]} exited with {error.returncode}')
    except (OSError, ValueError, getpass.GetPassWarning, subprocess.TimeoutExpired) as error:
        sys.exit(f'Rehearsal failed: {error}')
