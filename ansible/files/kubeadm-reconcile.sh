#!/bin/bash
set -euo pipefail

api_address=$1
upload=$2
kubernetes=${3:-/etc/kubernetes}
input=$kubernetes/kubeadm-reconcile.yaml
manifests=$kubernetes/manifests
components=(kube-apiserver kube-controller-manager kube-scheduler)
release='v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'

die() { echo "$*" >&2; exit 1; }

image_version() {
    sed -nE "s#^ +image: +[^ ]*/$1:([^ ]+) *\$#\1#p" "$2/$1.yaml"
}

# The service and upgrade take the same lock, including across manual retries.
exec 9>"$kubernetes/.node-lifecycle.lock"
flock -n 9 || die "another node lifecycle operation is running"

placeholder=$(sed -nE 's/^[[:space:]]*kubernetesVersion[[:space:]]*:[[:space:]]*(.*)$/\1/p' "$input")
[[ $placeholder == RUNNING ]] || die "$input must contain exactly one kubernetesVersion: RUNNING"
version=$(image_version kube-apiserver "$manifests")
[[ $version =~ ^${release}$ ]] || die "expected exactly one release tag in the kept kube-apiserver manifest"
for component in "${components[@]}"; do
    [[ $(image_version "$component" "$manifests") == "$version" ]] ||
        die "$component differs from kube-apiserver ($version); recover the interrupted upgrade first"
done

# Render away from kubelet's watched directory, on the same filesystem, so
# unchanged manifests are untouched and changed ones can be renamed atomically.
attempt=$(mktemp -d "$kubernetes/.reconcile.XXXXXX")
trap 'rm -rf -- "$attempt"' EXIT
config=$attempt/kubeadm.yaml
sed "s/^kubernetesVersion: RUNNING\$/kubernetesVersion: $version/" "$input" > "$config"
grep -qxF "kubernetesVersion: $version" "$config" || die "could not resolve the reconciliation input"
KUBEADM_INIT_DRYRUN_DIR=$attempt kubeadm init phase control-plane all --dry-run --config "$config"
for component in "${components[@]}"; do
    [[ $(image_version "$component" "$attempt") == "$version" ]] ||
        die "kubeadm did not render $component at $version"
done
for component in "${components[@]}"; do
    if ! cmp -s "$attempt/$component.yaml" "$manifests/$component.yaml"; then
        mv -f "$attempt/$component.yaml" "$manifests/$component.yaml"
    fi
done

if [[ $upload == true ]]; then
    server="https://$api_address:6443"
    for _ in $(seq 60); do
        if curl --max-time 5 -fsS --cacert "$kubernetes/pki/ca.crt" "$server/readyz" >/dev/null; then
            ready=true
            break
        fi
        sleep 5
    done
    [[ ${ready:-false} == true ]] || die "local API server did not become ready"
    stored=$(kubectl --kubeconfig "$kubernetes/admin.conf" --server "$server" --request-timeout=10s \
        -n kube-system get configmap kubeadm-config -o 'jsonpath={.data.ClusterConfiguration}' |
        sed -n 's/^kubernetesVersion: //p')
    [[ $stored == "$version" ]] || die "stored kubeadm version ($stored) differs from local manifests ($version)"
    kubeadm init phase upload-config kubeadm --kubeconfig "$kubernetes/admin.conf" --config "$config"
fi
rm "$input"
