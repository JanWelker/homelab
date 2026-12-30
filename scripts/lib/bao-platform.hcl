path "kv/data/arc-runners/*" {
  capabilities = ["read"]
}
path "kv/metadata/arc-runners/*" {
  capabilities = ["read", "list"]
}
path "kv/data/backup/nas-etcd" {
  capabilities = ["read"]
}
path "kv/data/backup/nas-openbao" {
  capabilities = ["read"]
}
path "kv/data/backup/nas-velero" {
  capabilities = ["read"]
}
path "kv/data/cilium/*" {
  capabilities = ["read"]
}
path "kv/metadata/cilium/*" {
  capabilities = ["read", "list"]
}
path "kv/data/cert-manager/*" {
  capabilities = ["read"]
}
path "kv/metadata/cert-manager/*" {
  capabilities = ["read", "list"]
}
path "kv/data/external-dns/*" {
  capabilities = ["read"]
}
path "kv/metadata/external-dns/*" {
  capabilities = ["read", "list"]
}
path "kv/data/advent-wollbi/oidc" {
  capabilities = ["read"]
}
path "kv/data/fest-wollbi/oidc" {
  capabilities = ["read"]
}
path "kv/data/dependency-track/oidc" {
  capabilities = ["read"]
}
path "kv/data/vaultwarden/oidc" {
  capabilities = ["read"]
}
path "kv/data/authentik/*" {
  capabilities = ["create", "read", "update"]
}
path "kv/metadata/authentik/*" {
  capabilities = ["create", "read", "update", "list"]
}
path "kv/data/monitoring/*" {
  capabilities = ["create", "read", "update"]
}
path "kv/metadata/monitoring/*" {
  capabilities = ["create", "read", "update", "list"]
}
path "kv/data/velero/*" {
  capabilities = ["create", "read", "update"]
}
path "kv/metadata/velero/*" {
  capabilities = ["create", "read", "update", "list"]
}
