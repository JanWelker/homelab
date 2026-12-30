#!/usr/bin/env bash
# Once, on a cluster initialised with the Shamir seal: moves it to the static
# seal, so that a restarted replica unseals itself.
#
#   make bao-seal-migrate
#
# Run it twice. Before the seal stanza is live it only creates the key and its
# Secret, which a pod restarting after the merge cannot start without. Once
# ArgoCD has synced the stanza, and with a snapshot taken, it restarts each
# replica onto it, standbys first, and gives each one a threshold of the Shamir
# shares with the migrate flag. The storage is re-keyed when a restarted
# standby takes over from the old active replica, which is the one moment
# without an active node. Afterwards the key goes to the password manager and
# a new snapshot is due: the older ones still carry the Shamir seal.
#
# Safe to re-run at any point: it reads each replica's state and does what is
# left. It stops before restarting the next replica whenever the last one did
# not unseal, because two sealed replicas are a lost quorum.
set -euo pipefail

CONFIGMAP="${CONFIGMAP:-openbao-config}"
# How long to wait for a restarted replica, and for the cluster to settle.
TIMEOUT="${TIMEOUT:-300}"

# shellcheck source=lib/bao.sh source-path=SCRIPTDIR
. "$(dirname "${BASH_SOURCE[0]}")/lib/bao.sh"

# One line per replica, "<state> <role>". The states:
#
#   shamir   unsealed on the Shamir seal: not restarted yet
#   migrate  restarted and sealed, waiting for shares with the migrate flag
#   waiting  unsealed with them, while the active replica is still on Shamir.
#            OpenBao answers every status and health call with an error until
#            the storage is re-keyed, so the liveness probe restarts a replica
#            left in this state for about a minute and it is `migrate` again
#   static   unsealed on the static seal: done
#   sealed   sealed and not asking for shares: starting up, or the key in the
#            Secret did not open the storage
#   down     no answer
pod_state() {
  { kubectl -n "$NAMESPACE" exec "$1" -- bao status -format=json 2>&1 || true; } | uv run python -c '
import json, sys
text = sys.stdin.read()
if "does not match loaded type" in text:
    print("waiting standby")
    sys.exit()
try:
    # `bao status` exits 2 when sealed, and kubectl then adds a line after the
    # JSON, so decode the first document and ignore what follows.
    status, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
except ValueError:
    print("down -")
    sys.exit()
role = "active" if status.get("is_self") else "standby"
if not status.get("initialized"):
    print("down -")
elif status.get("sealed"):
    print("migrate -" if status.get("migration") else "sealed -")
else:
    print(status.get("type", "down"), role)
'
}

state_of() { pod_state "$1" | cut -d' ' -f1; }

# Polls until the replica is in one of the given states and prints it. `sealed`
# and `down` are what a starting pod passes through, so they are never waited
# for; at the deadline it prints the state it is stuck in and fails.
wait_for_state() {
  local pod="$1" wanted=" $2 " deadline=$((SECONDS + TIMEOUT)) state
  while :; do
    state="$(state_of "$pod")"
    case "$wanted" in *" $state "*) echo "$state"; return 0 ;; esac
    [ "$SECONDS" -lt "$deadline" ] || { echo "$state"; return 1; }
    sleep 3
  done
}

# Each share travels on stdin, as lib/bao.sh explains for every other value.
# As JSON, because `migrate` must be a boolean and `bao write key=value` sends
# every value as a string, which sys/unseal refuses.
feed_shares() {
  local pod="$1" index
  for index in $(seq 0 $((threshold - 1))); do
    printf '{"key":"%s","migrate":true}' "${shares[$index]}" \
      | kubectl -n "$NAMESPACE" exec -i "$pod" -- bao write sys/unseal - >/dev/null
  done
}

stop_here() {
  echo "ERROR: $1" >&2
  echo "       Stopping before another replica is restarted, so the quorum holds." >&2
  echo "       Re-run once it is understood; see docs/platform/openbao.md#a-sealed-replica" >&2
  exit 1
}

# Gives a replica that asks for them its shares and checks it took them.
unseal_migrating() {
  local pod="$1" state
  feed_shares "$pod"
  state="$(wait_for_state "$pod" "waiting static")" \
    || stop_here "${pod} is '${state}' after a threshold of shares."
  printf '  %-12s unsealed with the shares (%s)\n' "$pod" "$state"
}

restart_onto_static() {
  local pod="$1" state
  printf '  %-12s restarting\n' "$pod"
  kubectl -n "$NAMESPACE" delete pod "$pod" --wait=true >/dev/null
  state="$(wait_for_state "$pod" "migrate waiting static")" \
    || stop_here "${pod} is '${state}' ${TIMEOUT}s after its restart."
  if [ "$state" = "migrate" ]; then
    unseal_migrating "$pod"
  else
    printf '  %-12s unsealed itself\n' "$pod"
  fi
}

echo "### Seal key"
bao_ensure_seal_key

# Both arrive in one sync: the stanza in the config, and the volume the key is
# read from in the pod template.
live="$(kubectl -n "$NAMESPACE" get configmap "$CONFIGMAP" -o json | uv run python -c '
import json, sys
data = json.load(sys.stdin).get("data", {})
print("yes" if any("seal \"static\"" in value for value in data.values()) else "no")
')"
volumes="$(kubectl -n "$NAMESPACE" get statefulset "$STATEFULSET" \
  -o jsonpath='{.spec.template.spec.volumes[*].secret.secretName}')"
case "${live}: ${volumes} " in
  "yes:"*" ${SEAL_SECRET} "*) ;;
  *)
    cat <<EOF

The Secret is in place, and the seal stanza is not live yet: nothing was
restarted. Merge the change, wait for ArgoCD to sync the openbao Application,
then run this again.
EOF
    exit 0
    ;;
esac

pods="$(bao_pods)"
[ -n "$pods" ] || { echo "ERROR: no pods matching ${SELECTOR} in ${NAMESPACE}" >&2; exit 1; }

echo
echo "### Replicas"
pending=0
for pod in $pods; do
  read -r state role <<<"$(pod_state "$pod")"
  printf '  %-12s %s %s\n' "$pod" "$state" "$role"
  case "$state" in
    static) ;;
    shamir | migrate | waiting) pending=1 ;;
    *) stop_here "${pod} is '${state}'. Every replica must answer before the migration starts." ;;
  esac
done

if [ "$pending" -eq 0 ]; then
  echo
  echo "Every replica is unsealed on the static seal -- nothing to do."
  exit 0
fi

[ -f "$KEYFILE" ] || {
  echo "ERROR: ${KEYFILE} not found. The migration needs the Shamir shares;" >&2
  echo "       put the file back from the password manager for this run." >&2
  exit 1
}

# Read into an array the long way round: macOS ships bash 3.2, which has no
# mapfile, and this is the deployment host's default shell.
shares=()
while IFS= read -r share; do
  shares+=("$share")
done < <(uv run python -c '
import json, sys
with open(sys.argv[1]) as handle:
    data = json.load(handle)
print("\n".join(data.get("unseal_keys_b64") or data.get("keys_base64") or []))
' "$KEYFILE")
threshold="$(json_get "$KEYFILE" unseal_threshold)"
threshold="${threshold:-3}"
[ "${#shares[@]}" -ge "$threshold" ] || {
  echo "ERROR: ${KEYFILE} holds ${#shares[@]} Shamir shares, fewer than the threshold of ${threshold}." >&2
  exit 1
}

if [ "${FORCE:-0}" != "1" ]; then
  [ -t 0 ] || { echo "ERROR: not a terminal; set FORCE=1 to restart the replicas without asking." >&2; exit 1; }
  cat <<EOF

This restarts every OpenBao replica, one at a time. No ExternalSecret resolves
for the seconds between the old active replica stopping and a standby taking
over. Take a snapshot first: docs/operations/backups.md#openbao
EOF
  read -r -p "Continue? [y/N] " answer
  case "$answer" in y | Y | yes) ;; *) echo "Nothing was restarted."; exit 1 ;; esac
fi

echo
echo "### Migrating"

# A replica already asking for shares comes first: an earlier run was
# interrupted, or the liveness probe restarted it.
for pod in $pods; do
  [ "$(state_of "$pod")" != "migrate" ] || unseal_migrating "$pod"
done

# Highest ordinal first. A replica that is `waiting` fails its readiness probe,
# and the StatefulSet recreates a deleted pod only while every lower ordinal is
# Ready, so restarting upwards would leave the next one missing until the
# liveness probe had sealed this one again.
for pod in $(printf '%s\n' "$pods" | sort -r); do
  read -r state role <<<"$(pod_state "$pod")"
  [ "$state" = "shamir" ] && [ "$role" = "standby" ] || continue
  restart_onto_static "$pod"
done

# The handover: every other replica has to be unsealed when the active one
# stops, and the probe may have sealed one again in the meantime.
for pod in $pods; do
  [ "$(state_of "$pod")" != "migrate" ] || unseal_migrating "$pod"
done

for pod in $pods; do
  [ "$(state_of "$pod")" = "shamir" ] || continue
  restart_onto_static "$pod"
done

echo
echo "### Settling"
deadline=$((SECONDS + TIMEOUT))
while :; do
  unsettled=""
  for pod in $pods; do
    state="$(state_of "$pod")"
    [ "$state" != "migrate" ] || { unseal_migrating "$pod"; state="$(state_of "$pod")"; }
    [ "$state" = "static" ] || unsettled="${unsettled} ${pod}=${state}"
  done
  [ -n "$unsettled" ] || break
  [ "$SECONDS" -lt "$deadline" ] || stop_here "not on the static seal after ${TIMEOUT}s:${unsettled}"
  sleep 5
done

for pod in $pods; do
  read -r state role <<<"$(pod_state "$pod")"
  printf '  %-12s %s %s\n' "$pod" "$state" "$role"
done

cat <<EOF

Done. Every replica unseals itself from the ${SEAL_SECRET} Secret now.

>>> Copy ${SEAL_KEYFILE} into the password manager, beside the shares.
>>> It decrypts every secret the cluster holds and every snapshot from here on;
>>> without it both are lost, and no share can replace it. Delete the file
>>> afterwards: the cluster keeps its own copy in the Secret.
>>>
>>> The shares in ${KEYFILE} unseal nothing any more. They are
>>> the recovery shares now, which authorise a new root token.
>>>
>>> Take a snapshot now. The ones from before today still carry the Shamir
>>> seal: docs/operations/backups.md#openbao
EOF
