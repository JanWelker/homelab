# shellcheck shell=bash
# Shared by the bao-*.sh scripts and claude-session-pat.sh: reaching OpenBao
# through the pod, logging in as the operator, and writing a path. Sourced,
# never run.

NAMESPACE="${NAMESPACE:-openbao}"
POD="${POD:-openbao-0}"
KEYFILE="${KEYFILE:-output/credentials/openbao-init.json}"
# The userpass login `make bao-init` (or `make bao-rotate-root`) creates in
# place of the root token. See docs/platform/openbao.md#operator-credential.
OPERATOR_FILE="${OPERATOR_FILE:-output/credentials/openbao-operator.json}"
OPERATOR_USER="${OPERATOR_USER:-operator}"
OPERATOR_POLICY="${OPERATOR_POLICY:-operator}"
# The static seal's key: the operator's copy, base64 on one line, and the
# Secret every replica mounts. See docs/platform/openbao.md#seal-key
SEAL_KEYFILE="${SEAL_KEYFILE:-output/credentials/openbao-seal.key}"
SEAL_SECRET="${SEAL_SECRET:-openbao-seal}"
SEAL_KEY_ID="${SEAL_KEY_ID:-key1}"
SELECTOR="${SELECTOR:-app.kubernetes.io/name=openbao}"
STATEFULSET="${STATEFULSET:-openbao}"

# Which token the pod has cached: operator, generated-root, root or empty. The
# first two are revoked on exit; revoking the init root token by accident
# would lock out a cluster that has no operator credential yet.
BAO_SESSION=""

bao() { kubectl -n "$NAMESPACE" exec "$POD" -- bao "$@"; }
bao_in() { kubectl -n "$NAMESPACE" exec -i "$POD" -- bao "$@"; }

json_get() {
  uv run python -c '
import json, sys
with open(sys.argv[1]) as handle:
    print(json.load(handle).get(sys.argv[2], ""))
' "$1" "$2"
}

# `bao status` exits 2 when sealed and 1 when it cannot reach the server, so
# this tolerates a non-zero exit and reads the JSON instead. Prints True, False
# or nothing.
bao_status_field() {
  kubectl -n "$NAMESPACE" exec "$1" -- bao status -format=json 2>/dev/null \
    | uv run python -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1],""))' "$2" 2>/dev/null || true
}

bao_pods() {
  kubectl -n "$NAMESPACE" get pods -l "$SELECTOR" \
    -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' | sort
}

bao_require_unsealed() {
  [ "$(bao_status_field "$POD" sealed)" = "False" ] || {
    echo "ERROR: ${POD} is sealed. See docs/platform/openbao.md#a-sealed-replica" >&2
    exit 1
  }
}

# A replica unseals itself as soon as it has joined Raft; this waits for all
# of them, and returns non-zero naming the ones that did not. Counted against
# the StatefulSet, which creates each pod only once the one before is Ready.
bao_wait_unsealed() {
  local deadline=$((SECONDS + ${TIMEOUT:-300})) pod pending wanted unsealed
  wanted="$(kubectl -n "$NAMESPACE" get statefulset "$STATEFULSET" -o jsonpath='{.spec.replicas}')"
  while :; do
    pending=""
    unsealed=0
    for pod in $(bao_pods); do
      if [ "$(bao_status_field "$pod" sealed)" = "False" ]; then
        unsealed=$((unsealed + 1))
      else
        pending="${pending} ${pod}"
      fi
    done
    [ "$unsealed" -lt "${wanted:-1}" ] || return 0
    [ "$SECONDS" -lt "$deadline" ] || {
      echo "ERROR: ${unsealed} of ${wanted} replicas unsealed; sealed:${pending:- none, the rest do not exist yet}." >&2
      echo "       See docs/platform/openbao.md#a-sealed-replica" >&2
      return 1
    }
    sleep 5
  done
}

# Creates the Secret the replicas mount their seal key from, generating the key
# into SEAL_KEYFILE first unless that file exists. Neither is ever overwritten:
# a second key opens nothing the first one sealed. A Secret that exists is only
# compared with the file, or left alone when the file has been moved away.
#
# The file's one line is the Secret's `data` value as it stands, so the key
# reaches the API server on stdin and the pod as 32 raw bytes; OpenBao refuses
# an encoded key that ends in a newline. Immutable, so nothing edits it in
# place, and out of Velero's resource backup, which holds Secrets as plain JSON
# beside the snapshots this key opens.
bao_ensure_seal_key() {
  local key stored

  if kubectl -n "$NAMESPACE" get secret "$SEAL_SECRET" >/dev/null 2>&1; then
    if [ ! -f "$SEAL_KEYFILE" ]; then
      echo "    ${SEAL_SECRET} Secret   already exists; no ${SEAL_KEYFILE} to compare it with"
      return 0
    fi
    stored="$(kubectl -n "$NAMESPACE" get secret "$SEAL_SECRET" -o jsonpath="{.data.${SEAL_KEY_ID}}")"
    [ "$stored" = "$(tr -d '[:space:]' <"$SEAL_KEYFILE")" ] || {
      echo "ERROR: Secret ${NAMESPACE}/${SEAL_SECRET} holds a different key than ${SEAL_KEYFILE}." >&2
      echo "       Nothing was changed. See docs/platform/openbao.md#seal-key" >&2
      exit 1
    }
    echo "    ${SEAL_SECRET} Secret   already holds the key in ${SEAL_KEYFILE}"
    return 0
  fi

  if [ -f "$SEAL_KEYFILE" ]; then
    echo "    seal key              read from ${SEAL_KEYFILE}"
  else
    mkdir -p "$(dirname "$SEAL_KEYFILE")"
    chmod 0700 "$(dirname "$SEAL_KEYFILE")"
    (
      umask 077
      uv run python -c '
import base64, secrets, sys
with open(sys.argv[1], "x") as handle:
    handle.write(base64.b64encode(secrets.token_bytes(32)).decode() + "\n")
' "$SEAL_KEYFILE"
    )
    chmod 0600 "$SEAL_KEYFILE"
    echo "    seal key              generated into ${SEAL_KEYFILE}"
  fi

  key="$(tr -d '[:space:]' <"$SEAL_KEYFILE")"
  printf '%s' "$key" | uv run python -c '
import base64, sys
try:
    ok = len(base64.b64decode(sys.stdin.read(), validate=True)) == 32
except ValueError:
    ok = False
sys.exit(0 if ok else 1)
' || {
    echo "ERROR: ${SEAL_KEYFILE} is not 32 bytes in base64." >&2
    exit 1
  }

  kubectl create -f - >/dev/null <<EOF
apiVersion: v1
kind: Secret
metadata:
  name: ${SEAL_SECRET}
  namespace: ${NAMESPACE}
  labels:
    app.kubernetes.io/name: openbao
    velero.io/exclude-from-backup: "true"
immutable: true
type: Opaque
data:
  ${SEAL_KEY_ID}: ${key}
EOF
  echo "    ${SEAL_SECRET} Secret   created in ${NAMESPACE}"
}

# The operator's token lives at most an hour (its token_ttl), so one left
# behind by a dropped connection expires on its own; the EXIT trap revokes it
# sooner.
bao_cleanup() {
  if [ "$BAO_SESSION" = "operator" ] || [ "$BAO_SESSION" = "generated-root" ]; then
    bao token revoke -self >/dev/null 2>&1 || true
  fi
  # shellcheck disable=SC2016 # $HOME is the pod's
  kubectl -n "$NAMESPACE" exec "$POD" -- sh -c 'rm -f "$HOME/.bao-token"' >/dev/null 2>&1 || true
  BAO_SESSION=""
}

bao_login_operator() {
  local password
  password="$(json_get "$OPERATOR_FILE" password)"
  [ -n "$password" ] || { echo "ERROR: no password in ${OPERATOR_FILE}" >&2; exit 1; }
  printf '%s' "$password" \
    | bao_in login -method=userpass username="$OPERATOR_USER" password=- >/dev/null
  BAO_SESSION=operator
}

bao_login_root() {
  local root_token
  root_token="$(json_get "$KEYFILE" root_token)"
  [ -n "$root_token" ] || return 1
  printf '%s' "$root_token" | bao_in login - >/dev/null 2>&1 || return 1
  BAO_SESSION=root
}

# Fails early, before anything is prompted for, when OpenBao cannot be written
# to; otherwise logs in and logs out again when the caller exits. The operator
# credential wins; the root token is only a fallback for a cluster initialised
# before it existed, until `make bao-rotate-root` revokes it.
bao_login() {
  bao_require_unsealed

  if [ -f "$OPERATOR_FILE" ]; then
    bao_login_operator
  elif [ -f "$KEYFILE" ] && bao_login_root; then
    echo "WARNING: logged in with the root token. Run 'make bao-rotate-root'." >&2
  else
    echo "ERROR: neither ${OPERATOR_FILE} nor a valid root token in ${KEYFILE}." >&2
    echo "       See docs/platform/openbao.md#generating-a-root-token" >&2
    exit 1
  fi
  trap bao_cleanup EXIT
}

# For what the operator may not do: policies and auth roles. On a cluster
# whose init root token is still in the key file that token serves; on any
# other it asks for a generated one, which is revoked when the caller exits.
# See docs/platform/openbao.md#generating-a-root-token
bao_login_root_or_generated() {
  local token
  bao_require_unsealed
  trap bao_cleanup EXIT

  if [ -f "$KEYFILE" ] && bao_login_root; then
    return 0
  fi
  echo "The operator login cannot write policies. Paste a generated root token" >&2
  echo "(docs/platform/openbao.md#generating-a-root-token, steps 1 to 4):" >&2
  read -rs token
  [ -n "$token" ] || { echo "ERROR: no token given." >&2; exit 1; }
  printf '%s' "$token" | bao_in login - >/dev/null 2>&1 || {
    echo "ERROR: OpenBao refused that token." >&2
    exit 1
  }
  BAO_SESSION=generated-root
}

# Idempotent: enables userpass, writes the policy, and (re)writes the user with
# the password from OPERATOR_FILE, generating that file first if it is missing.
# Needs a token that can write policies and auth config: root, at init or at
# rotation. The file is written before the user, so a failure in between is
# repaired by re-running.
bao_create_operator() {
  local password

  if ! bao auth list -format=json 2>/dev/null \
    | uv run python -c 'import json,sys; sys.exit(0 if "userpass/" in json.load(sys.stdin) else 1)' 2>/dev/null; then
    bao auth enable userpass >/dev/null
    echo "    userpass auth         enabled"
  else
    echo "    userpass auth         already enabled"
  fi

  # Everything make bao-secrets, make claude-session-pat and the rotation
  # runbook do on kv/, plus Raft snapshots for backups. Policies, auth methods
  # and snapshot restores need a root token from generate-root -- whose
  # endpoints need a token since OpenBao 2.6, so the operator may start and
  # feed an attempt; the recovery shares are still what completes it.
  bao_in policy write "$OPERATOR_POLICY" - <<'EOF' >/dev/null
path "kv/data/*" {
  capabilities = ["create", "read", "update", "delete"]
}
path "kv/metadata/*" {
  capabilities = ["create", "read", "update", "delete", "list"]
}
path "sys/storage/raft/snapshot" {
  capabilities = ["read"]
}
path "sys/generate-root-token/attempt" {
  capabilities = ["read", "update", "delete"]
}
path "sys/generate-root-token/update" {
  capabilities = ["update"]
}
path "sys/decode-token" {
  capabilities = ["update"]
}
EOF
  echo "    ${OPERATOR_POLICY} policy       written (kv/, raft snapshots, generate-root)"

  if [ ! -f "$OPERATOR_FILE" ]; then
    (
      umask 077
      uv run python -c '
import json, secrets, sys
with open(sys.argv[1], "x") as handle:
    json.dump({"username": sys.argv[2], "password": secrets.token_urlsafe(32)}, handle)
    handle.write("\n")
' "$OPERATOR_FILE" "$OPERATOR_USER"
    )
    chmod 0600 "$OPERATOR_FILE"
    echo "    operator credential   generated into ${OPERATOR_FILE}"
  fi

  password="$(json_get "$OPERATOR_FILE" password)"
  printf '%s' "$password" | bao_in write "auth/userpass/users/${OPERATOR_USER}" \
    password=- token_policies="$OPERATOR_POLICY" token_ttl=1h token_max_ttl=1h >/dev/null
  echo "    ${OPERATOR_USER} user         written (token TTL 1h)"
}

# Logs in as the operator and checks the capabilities the scripts rely on.
# Returns non-zero, without exiting, so the caller can keep the root token.
bao_verify_operator() {
  local caps
  bao_login_operator || return 1
  caps="$(bao token capabilities kv/data/operator-check 2>/dev/null || true)"
  case "$caps" in *create*) ;; *) return 1 ;; esac
  caps="$(bao token capabilities kv/metadata/operator-check 2>/dev/null || true)"
  case "$caps" in *delete*) ;; *) return 1 ;; esac
}

# Revokes the root token cached in the pod. Its children go with it; the
# operator's and ESO's tokens come from auth methods and are not children.
bao_revoke_root() {
  bao_login_root || return 1
  bao token revoke -self >/dev/null
  BAO_SESSION=""
  bao_cleanup
}

# Drops the dead root_token from the key file once the token is revoked, so
# the file holds the recovery shares and nothing that looks like a credential.
# Rewritten in place through a temporary file, mode 0600.
strip_root_token() {
  [ -f "$KEYFILE" ] || return 0
  uv run python -c '
import json, os, sys
path = sys.argv[1]
with open(path) as handle:
    data = json.load(handle)
if data.pop("root_token", None) is None:
    sys.exit(0)
tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")
os.replace(tmp, path)
' "$KEYFILE"
}

exists() {
  bao kv get -mount=kv "$1" >/dev/null 2>&1
}

# Values travel on stdin at both ends: NUL-separated into the local interpreter
# that builds the JSON, and as JSON into the pod. Neither process list shows
# them, and this shell's history never sees them.
#
# The JSON is built into a variable before anything is piped. `kubectl exec -i`
# reads stdin once, as the remote command starts: a producer that is not ready
# by then -- `uv run python` starting an interpreter is easily slow enough --
# hands the pod an empty stream. A pipeline starting with `uv run` loses the
# secret that way, and reports success while doing it; a `printf` of a string
# that already exists has nothing to be late with.
put() {
  local path="$1" json
  shift
  json="$(printf '%s\0' "$@" | uv run python -c '
import json, sys
pairs = sys.stdin.buffer.read().split(b"\0")[:-1]
print(json.dumps(dict(p.decode().split("=", 1) for p in pairs)))
')"
  printf '%s' "$json" | bao_in kv put -mount=kv "$path" - >/dev/null
  printf '  %-24s written\n' "kv/${path}"
}
