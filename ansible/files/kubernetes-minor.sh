#!/bin/bash
set -euo pipefail

action=$1
version=$2
digest=$3
shift 3
state=${KUBERNETES_STATE_DIR:-/opt/homelab-kubernetes}
kubernetes=${KUBERNETES_CONFIG_DIR:-/etc/kubernetes}
directory=$state/$version
image=kubernetes-$version-x86-64.raw

die() { echo "$*" >&2; exit 1; }
[[ $version =~ ^v[1-9][0-9]*\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || die "invalid release: $version"
[[ $digest =~ ^[0-9a-f]{64}$ ]] || die "invalid sysext SHA-256"

verify() {
    local checksum
    checksum=$(cat "$1/kubeadm.sha256") || die "no staged kubeadm checksum for $version"
    [[ $checksum =~ ^[0-9a-f]{64}$ ]] || die "invalid kubeadm SHA-256"
    printf '%s  %s\n' "$digest" "$1/$image" "$checksum" "$1/kubeadm" | sha256sum -c ||
        die "staged Kubernetes artifacts failed verification"
    [[ $("$1/kubeadm" version -o short) == "$version" ]] || die "staged kubeadm is not $version"
}

# Hold the lock from verification until the relevant operation has finished.
exec 9>"$kubernetes/.node-lifecycle.lock"
flock -n 9 || die "another node lifecycle operation is running"

case "$action" in
    stage)
        [[ $(uname -m) == x86_64 ]] || die "the inventory pins an x86-64 sysext"
        install -d -m 0700 "$state" "$directory"
        if (verify "$directory") >/dev/null 2>&1; then
            echo "already staged: $version"
            exit 0
        fi
        tmp=$(mktemp -d "$directory/.stage.XXXXXX")
        trap 'rm -rf -- "$tmp"' EXIT
        bakery=https://github.com/flatcar/sysext-bakery/releases/download
        releases=https://dl.k8s.io/release
        curl --fail --silent --show-error --location --retry 3 --max-time 600 \
            "$bakery/kubernetes-$version/$image" -o "$tmp/$image"
        for file in kubeadm kubeadm.sha256; do
            curl --fail --silent --show-error --location --retry 3 --max-time 600 \
                "$releases/$version/bin/linux/amd64/$file" -o "$tmp/$file"
        done
        chmod 0700 "$tmp/kubeadm"
        verify "$tmp"
        mv -f "$tmp/$image" "$tmp/kubeadm" "$tmp/kubeadm.sha256" "$directory/"
        echo "staged: $version"
        ;;
    upgrade)
        [[ ! -e /run/homelab-reprovision-pending && ! -e "$kubernetes/kubeadm-reconcile.yaml" ]] ||
            die "reprovision or kubeadm reconciliation is pending"
        for pending in "$state"/*/upgrade-pending; do
            [[ ! -e "$pending" || $pending == "$directory/upgrade-pending" ]] ||
                die "finish the interrupted kubeadm upgrade: $pending"
        done
        verify "$directory"
        if [[ -f "$directory/ready-to-activate" && ! -e "$directory/upgrade-pending" ]]; then
            echo "already upgraded: $version"
            exit 0
        fi
        touch "$directory/upgrade-pending"
        "$directory/kubeadm" upgrade "$@"
        touch "$directory/ready-to-activate"
        rm "$directory/upgrade-pending"
        ;;
    prepare-activation)
        verify "$directory"
        [[ -f "$directory/ready-to-activate" && ! -e "$directory/upgrade-pending" ]] ||
            die "kubeadm upgrade has not completed on this node"
        store=${KUBERNETES_EXTENSION_DIR:-/opt/extensions/kubernetes}
        # Keep the verified staged copy and the old sysext. Only Ignition at
        # the subsequent reset switches the symlink, together with the minor pin.
        if [[ ! "$directory/$image" -ef "$store/$image" ]]; then
            ln -f "$directory/$image" "$store/$image"
        fi
        ;;
    *) die "unknown Kubernetes upgrade action: $action" ;;
esac
