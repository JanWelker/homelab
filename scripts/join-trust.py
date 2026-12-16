"""Print the kubeadm discovery option for a single-cluster bootstrap kubeconfig."""

import base64
import hashlib
import pathlib
import subprocess
import sys

import yaml


def discovery_option(path, vip):
    try:
        text = path.read_text()
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return '--discovery-token-unsafe-skip-ca-verification'

    config = yaml.safe_load(text)
    (entry,) = config['clusters']
    cluster = entry['cluster']
    if cluster['server'] != f'https://{vip}:6443':
        raise ValueError('unexpected API endpoint')
    ca = base64.b64decode(cluster['certificate-authority-data'], validate=True)
    key = subprocess.check_output(['openssl', 'x509', '-pubkey', '-noout'], input=ca)
    der = subprocess.check_output(['openssl', 'pkey', '-pubin', '-outform', 'DER'], input=key)
    return '--discovery-token-ca-cert-hash=sha256:' + hashlib.sha256(der).hexdigest()


if __name__ == '__main__':
    try:
        print(discovery_option(pathlib.Path(sys.argv[1]), sys.argv[2]))
    except KeyError, OSError, TypeError, ValueError, yaml.YAMLError, subprocess.CalledProcessError:
        # A YAML error can echo the line containing a credential.
        sys.exit('Cannot pin the cluster CA. Verify the VIP and refresh the saved kubeconfig.')
