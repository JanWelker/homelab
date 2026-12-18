#!/usr/bin/env bash
# Writes the OpenBao policies and Kubernetes auth roles the External Secrets
# Operator logs in with, one role per ClusterSecretStore in
# payload/platform/openbao/cluster-secret-store.yaml, and the one the nightly
# snapshot CronJob in payload/platform/backup/openbao-snapshot.yaml uses.
#
#   make bao-policies
#
# `make bao-init` runs this on a fresh cluster. An initialised cluster is left
# alone by bao-init, so a change here reaches the live one only through this
# target. Every run overwrites all three policies and roles; nothing else is
# touched. See docs/platform/openbao.md#kubernetes-auth.
#
#   role / policy                   store                  reaches
#   external-secrets                openbao                the platform's paths, writes three
#   external-secrets-apps           openbao-apps           kv/<caller's namespace>/
#   openbao-snapshot                (backup CronJob)       the Raft snapshot
set -euo pipefail

ESO_NAMESPACE="${ESO_NAMESPACE:-external-secrets}"
ESO_SERVICEACCOUNT="${ESO_SERVICEACCOUNT:-external-secrets-vault}"

# shellcheck source=lib/bao.sh source-path=SCRIPTDIR
. "$(dirname "${BASH_SOURCE[0]}")/lib/bao.sh"

bao_login_root_or_generated

echo "### Policies and roles"

# The apps policy names the caller's namespace through an identity template,
# which addresses the auth mount by its accessor.
accessor="$(bao auth list -format=json \
  | uv run python -c 'import json,sys; print(json.load(sys.stdin)["kubernetes/"]["accessor"])')"
namespace="{{identity.entity.aliases.${accessor}.metadata.service_account_namespace}}"

# A successful ESO refresh alone cannot distinguish the old broad policy
# from the named workload OIDC grants. Check the stored ACL, never KV data.
platform_policy="$(dirname "${BASH_SOURCE[0]}")/lib/bao-platform.hcl"
bao_in policy write external-secrets - <"$platform_policy" >/dev/null
applied="$(bao policy read external-secrets)"
if [[ "$applied" != "$(<"$platform_policy")" ]]; then
  echo "ERROR: external-secrets policy differs from $platform_policy after write" >&2
  exit 1
fi
echo "    external-secrets                policy written (write on authentik/, monitoring/ and velero/, read on the other platform paths)"

bao write auth/kubernetes/role/external-secrets \
  bound_service_account_names="$ESO_SERVICEACCOUNT" \
  bound_service_account_namespaces="$ESO_NAMESPACE" \
  policies=external-secrets \
  ttl=1h >/dev/null
echo "    external-secrets                role bound to ${ESO_NAMESPACE}/${ESO_SERVICEACCOUNT}"

# The same capabilities on the caller's own prefix only. The namespace comes
# from the ServiceAccount token OpenBao validated, not from the ExternalSecret.
bao_in policy write external-secrets-apps - <<POLICY >/dev/null
path "kv/data/${namespace}/*" {
  capabilities = ["create", "read", "update"]
}
path "kv/metadata/${namespace}/*" {
  capabilities = ["create", "read", "update", "list"]
}
POLICY
echo "    external-secrets-apps           policy written (kv/<namespace>/ of the caller)"

# The namespaces the openbao-apps store admits, read from the manifest so the
# list is written once; a new workload is one line there, then this target.
apps_namespaces="$(uv run python -c '
import sys, yaml
with open(sys.argv[1]) as handle:
    for doc in yaml.safe_load_all(handle):
        if doc and doc.get("kind") == "ClusterSecretStore" and doc["metadata"]["name"] == "openbao-apps":
            print(",".join(n for c in doc["spec"]["conditions"] for n in c.get("namespaces", [])))
' "$(dirname "${BASH_SOURCE[0]}")/../payload/platform/openbao/cluster-secret-store.yaml")"
[ -n "$apps_namespaces" ] || {
  echo "ERROR: no namespaces list on the openbao-apps store in cluster-secret-store.yaml." >&2
  exit 1
}

bao write auth/kubernetes/role/external-secrets-apps \
  bound_service_account_names="$ESO_SERVICEACCOUNT" \
  bound_service_account_namespaces="$apps_namespaces" \
  policies=external-secrets-apps \
  ttl=1h >/dev/null
echo "    external-secrets-apps           role bound to ${apps_namespaces}/${ESO_SERVICEACCOUNT}"

# The shared claude-agents role and policy are gone; deleting them is idempotent.
bao_in policy delete external-secrets-claude-agents >/dev/null 2>&1 || true
bao delete auth/kubernetes/role/external-secrets-claude-agents >/dev/null 2>&1 || true
echo "    external-secrets-claude-agents  policy and role removed"

# The snapshot is the whole barrier-encrypted store; reading it reveals nothing
# without the unseal keys, and this policy grants nothing else.
bao_in policy write openbao-snapshot - <<'POLICY' >/dev/null
path "sys/storage/raft/snapshot" {
  capabilities = ["read"]
}
POLICY
echo "    openbao-snapshot                policy written (read on sys/storage/raft/snapshot)"

BACKUP_NAMESPACE="${BACKUP_NAMESPACE:-backup}"
bao write auth/kubernetes/role/openbao-snapshot \
  bound_service_account_names=openbao-snapshot \
  bound_service_account_namespaces="$BACKUP_NAMESPACE" \
  policies=openbao-snapshot \
  ttl=10m >/dev/null
echo "    openbao-snapshot                role bound to ${BACKUP_NAMESPACE}/openbao-snapshot"
