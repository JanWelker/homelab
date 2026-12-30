# Offline checkpoints for #2217. Never feed keyrings or auth exports here.
def require($ok; $message): if $ok then . else error($message) end;
require(length == 3; "expected CephCluster, ceph status and mon dump")
| .[0] as $c | .[1] as $s | .[2] as $m
| $c.spec.security.cephx as $spec
| $c.status.cephx as $keys
| ["AUTH_INSECURE_CLIENT_KEY_TYPE", "AUTH_INSECURE_KEYS_ALLOWED",
   "AUTH_INSECURE_KEYS_CREATABLE"] as $legacy
| ["AUTH_EMERGENCY_CIPHERS_SET", "AUTH_INSECURE_ROTATING_SERVICE_KEY_TYPE",
   "AUTH_INSECURE_SERVICE_KEY_TYPE", "AUTH_INSECURE_SERVICE_TICKETS"] as $service
| require(IN($stage; "before","rotated","unmuted"); "unknown stage")
| ($stage == "before") as $before
| (if $before then 3 else 4 end) as $generation
| (if $before then "aes" else "aes256k" end) as $cipher
| require($c.status.phase == "Ready" and ($s.fsid | length) > 0
          and $s.fsid == $c.status.ceph.fsid and $m.fsid == $s.fsid
          and $s.monmap.epoch == $m.epoch and $m.epoch != null; "cluster or epoch mismatch")
| require(($s.quorum | unique | length) == 3 and ($m.mons | length) == 3
          and $s.mgrmap.available == true
          and ($s.mgrmap.num_standbys | type == "number" and . >= 1)
          and $s.osdmap.num_osds == 7 and $s.osdmap.num_up_osds == 7
          and $s.osdmap.num_in_osds == 7; "check quorum, managers and OSDs")
| require($s.pgmap.num_pgs > 0 and $s.pgmap.pgs_by_state ==
          [{state_name:"active+clean",count:$s.pgmap.num_pgs}]; "PGs not clean")
| require($s.health.status == "HEALTH_OK" and ($s.health.checks | type) == "object"
          and ($c.status.ceph.health == "HEALTH_OK")
          and ($c.status.ceph.details | type) == "object"; "check Ceph and Rook health")
| (if $before then $legacy + $service else $legacy end) as $expected
| require(($s.health.checks | keys) == ($expected | sort)
          and ($c.status.ceph.details | keys) == ($expected | sort); "unexpected health checks")
| (if $stage == "unmuted" then $legacy else $legacy + $service end) as $muted
| require(([$s.health.mutes[].code] | sort) == ($muted | sort)
          and all($s.health.mutes[]; .sticky == true); "unexpected live Ceph mutes")
| require(all($legacy[]; . as $id | $c.spec.healthCheck.muteHealthWarning[$id].policy == "mute")
          and all($service[]; . as $id | $c.spec.healthCheck.muteHealthWarning[$id].policy ==
              (if $stage == "unmuted" then "unmute" else "mute" end)); "check mute policies")
| require(all("csi","rbdMirrorPeer"; . as $k |
          $spec[$k].keyType == "aes" and $keys[$k].keyType == "aes"
          and $spec[$k].keyGeneration == 3 and $keys[$k].keyGeneration == 3);
          "client keys changed")
| require($spec.daemon.keyGeneration == $generation
          and $spec.daemon.keyRotationPolicy == "KeyGeneration"
          and $spec.daemon.keyType == (if $before then "aes" else null end)
          and all("admin","mon","mgr","osd","cephExporter","crashCollector";
                  . as $k | $keys[$k].keyGeneration == $generation)
          and $keys.mgr.keyType == $cipher; "daemon rotation incomplete")
| require($spec.allowedCiphers == null and $c.spec.cephConfig.mon.mon_auth_allow_insecure_key == "true"
          and ([$m.auth_allowed_ciphers[].name] | sort) == ["aes","aes256k"]
          and $m.auth_service_cipher.name == $cipher; "check monitor compatibility and tickets")
| "Snapshot passed: \($stage). Verify live mutes, gateways, workload I/O and PVC remounts separately."
