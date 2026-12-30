#!/usr/bin/env bash
# One-time OpenBao bootstrap: create the seal key, initialise, and configure
# everything the cluster needs before an ExternalSecret can resolve.
#
#   make bao-init
#
# Equivalent to docs/platform/openbao.md#bootstrap done by hand. It runs:
#
#   1. generate the static seal's key and create the Secret the pods mount;
#      they cannot start without it, and unseal themselves with it from then on
#   2. bao operator init -recovery-shares=5 -recovery-threshold=3
#   3. enable the kv v2 engine at kv/
#   4. enable the kubernetes auth method and point it at the TokenReview API
#   5. write ESO's policies and roles (scripts/bao-policies.sh, which
#      `make bao-policies` re-runs on a live cluster)
#   6. create the operator's userpass login, which the other scripts use, and
#      revoke the root token
#
# Step 1 never overwrites: a key file that exists is used, which is how a
# rebuild keeps the key its snapshots need, and a Secret that exists is only
# compared. Steps 3, 4 and 6 skip or rewrite what is already in place and
# step 5 overwrites, so this is safe to re-run against a half-finished
# bootstrap. Step 2 is not re-runnable by design: an initialised cluster is
# left alone; `make bao-rotate-root` does step 6 on a cluster initialised
# before it existed. Step 5 must come before step 6: the operator cannot write
# policies.
set -euo pipefail

NAMESPACE="${NAMESPACE:-openbao}"
POD="${POD:-openbao-0}"
KEYFILE="${KEYFILE:-output/credentials/openbao-init.json}"
KEY_SHARES="${KEY_SHARES:-5}"
KEY_THRESHOLD="${KEY_THRESHOLD:-3}"
# How long to wait for the pod to start, and for the replicas to unseal.
TIMEOUT="${TIMEOUT:-300}"

# shellcheck source=lib/bao.sh source-path=SCRIPTDIR
. "$(dirname "${BASH_SOURCE[0]}")/lib/bao.sh"

kubectl -n "$NAMESPACE" get pod "$POD" >/dev/null 2>&1 || {
  echo "ERROR: pod ${POD} not found in ${NAMESPACE}. Has ArgoCD synced OpenBao yet?" >&2
  exit 1
}

echo "### Seal key"
bao_ensure_seal_key

# A pod created before the Secret sits in ContainerCreating until the kubelet
# retries the mount, so wait for an answer rather than failing on the first.
deadline=$((SECONDS + TIMEOUT))
while :; do
  initialized="$(bao_status_field "$POD" initialized)"
  [ -n "$initialized" ] && break
  [ "$SECONDS" -lt "$deadline" ] || {
    echo "ERROR: ${POD} did not answer within ${TIMEOUT}s. kubectl -n ${NAMESPACE} describe pod ${POD}" >&2
    exit 1
  }
  sleep 5
done

if [ "$initialized" = "True" ]; then
  echo "${POD} is already initialised -- nothing else to do here."
  exit 0
fi

mkdir -p "$(dirname "$KEYFILE")"
chmod 0700 "$(dirname "$KEYFILE")"

[ -e "$KEYFILE" ] && {
  echo "ERROR: ${KEYFILE} already exists but the cluster is not initialised." >&2
  echo "       Those shares belong to another cluster. Move them out of the way first." >&2
  exit 1
}

[ -e "$OPERATOR_FILE" ] && {
  echo "ERROR: ${OPERATOR_FILE} already exists but the cluster is not initialised." >&2
  echo "       It belongs to another cluster. Move it out of the way first." >&2
  exit 1
}

echo
echo "### Initialising ${POD} (${KEY_SHARES} recovery shares, threshold ${KEY_THRESHOLD})"

umask 077
bao operator init \
  -recovery-shares="$KEY_SHARES" \
  -recovery-threshold="$KEY_THRESHOLD" \
  -format=json > "$KEYFILE"
chmod 0600 "$KEYFILE"

echo "    recovery shares and root token written to ${KEYFILE}"
echo "    waiting for every replica to join and unseal itself"
bao_wait_unsealed

# `bao login -` caches the token in the pod so the calls below do not carry it
# in their arguments. Cleared again at the end.
bao_login_root || { echo "ERROR: the root token in ${KEYFILE} was refused." >&2; exit 1; }
trap bao_cleanup EXIT

echo
echo "### Configuring"

has_mount() {
  bao secrets list -format=json 2>/dev/null \
    | uv run python -c 'import json,sys; print("yes" if sys.argv[1] in json.load(sys.stdin) else "no")' "$1" 2>/dev/null || echo no
}

has_auth() {
  bao auth list -format=json 2>/dev/null \
    | uv run python -c 'import json,sys; print("yes" if sys.argv[1] in json.load(sys.stdin) else "no")' "$1" 2>/dev/null || echo no
}

if [ "$(has_mount 'kv/')" = "yes" ]; then
  echo "    kv/ engine            already enabled"
else
  bao secrets enable -path=kv -version=2 kv >/dev/null
  echo "    kv/ engine            enabled (v2)"
fi

if [ "$(has_auth 'kubernetes/')" = "yes" ]; then
  echo "    kubernetes auth       already enabled"
else
  bao auth enable kubernetes >/dev/null
  echo "    kubernetes auth       enabled"
fi

# Written every run: it is idempotent, and it is the one setting that silently
# breaks every ExternalSecret if it drifts.
bao write auth/kubernetes/config \
  kubernetes_host="https://kubernetes.default.svc" >/dev/null
echo "    kubernetes auth       pointed at the in-cluster TokenReview API"

echo
NAMESPACE="$NAMESPACE" POD="$POD" KEYFILE="$KEYFILE" scripts/bao-policies.sh

echo
echo "### Replacing the root token"
bao_create_operator
bao_verify_operator || {
  echo "ERROR: the operator login does not work; the root token was NOT revoked." >&2
  exit 1
}
bao_revoke_root
strip_root_token
echo "    root token            revoked and removed from ${KEYFILE}; ${OPERATOR_FILE} is the login from now on"

cat <<EOF

Done. OpenBao is initialised, unsealed and ready to be populated:

  make bao-secrets

>>> Copy three files into a password manager now, somewhere that does not
>>> need this cluster to be running in order to read:
>>>
>>> ${SEAL_KEYFILE} is the seal key. It decrypts every secret
>>> the cluster holds and every snapshot; without it both are lost, and no
>>> share can replace it. The cluster keeps its own copy in the
>>> ${SEAL_SECRET} Secret, so delete the file afterwards.
>>>
>>> ${KEYFILE} holds the ${KEY_SHARES} recovery shares (its root token
>>> is revoked and removed). They authorise a new root token and unseal
>>> nothing. Delete it afterwards too.
>>>
>>> ${OPERATOR_FILE} is the login make bao-secrets uses. It reads and
>>> writes every kv/ path; keep it here, mode 0600.
EOF
