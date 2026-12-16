---
description: "Measure HTTPS availability through L2 and BGP during an Envoy restart, then verify Hubble redaction."
---

# Gateway continuity

For [#2125](https://github.com/JanWelker/homelab/issues/2125), use an isolated
environment with the same Cilium chart, Gateway Services and speaker topology.
Each DaemonSet's rolling update limits its own unavailability; it does not
coordinate with the other DaemonSet or withdraw a route. Changing the
strategy alone does not restart pods.
[Cilium sends Gateway traffic to the receiving node's Envoy][local-envoy].
With `externalTrafficPolicy: Cluster`, [BGP advertisement][bgp-policy] does not
depend on endpoints. `Local` is [incompatible with L2 announcements][l2-policy],
and Cilium's Gateway health-check port is not an Envoy readiness check.

## Controlled HTTPS checks

1. Agree a fixed post-restart observation window, maximum failed-request
   count or percentage, and maximum recovery time **per Gateway and path**
   before testing. Use anonymous probe routes
   with a known backend response (for example `200`), trusted TLS and stable
   backends. Check the generated Services, both rollout strategies, pod nodes
   and the lease for each Service in the lab:

    ```bash
    : "${LAB_CONTEXT:?set the isolated test context}"
    kubectl --context "$LAB_CONTEXT" -n kube-system get gateway
    kubectl --context "$LAB_CONTEXT" -n kube-system get svc \
      -l io.cilium.gateway/owning-gateway \
      -o custom-columns='NAME:.metadata.name,VIP:.status.loadBalancer.ingress[*].ip,POLICY:.spec.externalTrafficPolicy'
    kubectl --context "$LAB_CONTEXT" -n kube-system get ds cilium cilium-envoy \
      -o custom-columns='NAME:.metadata.name,TYPE:.spec.updateStrategy.type,MAX_UNAVAILABLE:.spec.updateStrategy.rollingUpdate.maxUnavailable'
    kubectl --context "$LAB_CONTEXT" -n kube-system get pods -l k8s-app=cilium-envoy -o wide
    kubectl --context "$LAB_CONTEXT" -n kube-system get leases \
      -o custom-columns='LEASE:.metadata.name,HOLDER:.spec.holderIdentity'
    ```

2. Probe each VIP from a Linux client on its L2 segment and from a separate
   routed client whose router learned the VIP via BGP. Run one loop per
   Gateway and path in parallel, with synchronized client clocks.
   `--resolve` preserves SNI, the HTTP host and certificate validation while
   bypassing DNS. Collect a clean baseline before the restart and continue
   through recovery. Verify L2 ingress by neighbor MAC and BGP ingress by
   router next-hop or per-flow observations (correlate the client source
   port). Under ECMP, prove that requests reached the target speaker; if
   they did not, repeat with lab routing that selects that speaker for the
   probe client. A healthy reply through another speaker alone is inconclusive.

    ```bash
    # Set PATH_LABEL (l2 or bgp), GATEWAY, HOST, VIP and PROBE_PATH first.
    : "${PATH_LABEL:?}" "${GATEWAY:?}" "${HOST:?}" "${VIP:?}" "${PROBE_PATH:?}"
    while true; do
      start=$(date -u +%s.%N)
      rc=0
      result=$(curl -q --silent --noproxy '*' --retry 0 --max-time 2 \
        --resolve "$HOST:443:$VIP" --output /dev/null \
        --write-out '%{http_code},%{local_port}' "https://$HOST$PROBE_PATH") || rc=$?
      printf '%s,%s,%s,%s\n' "$start" "$(date -u +%s.%N)" "$result" "$rc"
      sleep 0.25
    done | tee "$GATEWAY-$PATH_LABEL.csv" # start,end,HTTP status,source port,curl exit
    ```

3. Restart only the Envoy pod on the current L2 holder; repeat for the other
   VIP's holder if different, then for a BGP advertising node feeding the
   routed probes. Recheck the holder and router's installed next hops before
   each trial. Save the restart time and observe lease, route and pod changes
   alongside the probes. Wait for the replacement pod to become Ready and
   both paths to return to baseline before the next deletion.

    ```bash
    : "${LAB_CONTEXT:?set the isolated test context}" "${NODE:?set the target speaker}"
    pod=$(kubectl --context "$LAB_CONTEXT" -n kube-system get pods \
      -l k8s-app=cilium-envoy --field-selector "spec.nodeName=$NODE" -o name)
    # Run only with exactly one listed pod, after verifying the lab context.
    printf '%s\n' "$pod"
    date -u +%s.%N
    kubectl --context "$LAB_CONTEXT" -n kube-system delete "${pod:?no target pod}" --wait=false
    kubectl --context "$LAB_CONTEXT" -n kube-system get pods \
      -l k8s-app=cilium-envoy --field-selector "spec.nodeName=$NODE" -w
    ```

4. Record in #2125 the revision, target node, ingress evidence, budget,
   probe interval/timeout, and failed/total requests in the agreed window
   for each of the four streams. Count any curl failure
   or unexpected status as a failed request. Report time from restart to the
   first sustained success and the longest failure window (bounded by the
   successful probes on either side). Zero observed failures is limited by
   sampling. Record whether traffic moved or the same proxy recovered. If
   an unavailable proxy still receives traffic, stop rollout approval;
   test a readiness-aware upstream health gate or a speaker-by-speaker
   withdrawal before updating Envoy, with HTTPS verified before restoring
   each path. Repeat the same trials after adding a safeguard. Test loss of
   the speaker separately if measuring lease or route convergence: an
   Envoy-only restart may leave both the lease and the BGP session intact.

## Hubble query redaction

[#2086](https://github.com/JanWelker/homelab/pull/2086) enables source
redaction; [#2069](https://github.com/JanWelker/homelab/issues/2069) tracks
runtime verification and historical exposure.

1. After Cilium sync and agent rollout, send a fresh synthetic `GET` from an
   allowed client to a disposable plaintext HTTP route matched by a Cilium
   L7 rule. Use a unique path and a different query marker, neither secret.
   Ensure the rule allows the query and the backend answers successfully.

    ```bash
    : "${HTTP_PROBE_ORIGIN:?set the L7 test origin}"
    id=$(uuidgen)
    path="/hubble-$id"
    marker="query-$id"
    curl -q --fail --silent --show-error --output /dev/null \
      "$HTTP_PROBE_ORIGIN$path?probe=$marker"
    ```

2. Use the [Relay connection](../platform/cilium.md#health-check) promptly,
   and run the same filter against the emitting node's current static
   export (`/var/run/cilium/hubble/events.log`) with authorized access.
   Require a positive count of matching `GET` events in each and zero
   query-bearing events. Repeat across emitting agents to check rollout
   coverage. Compare only counts or booleans in reports.

    ```bash
    count_probe_flows() {
      jq -n --arg path "$path" --arg marker "$marker" '
        reduce (inputs | .flow.l7.http? // empty |
          select(.method == "GET" and (.url | contains($path)))) as $http
          ({matched: 0, query_present: 0};
           .matched += 1 |
           .query_present +=
             (if $http.url | (contains("?") or contains($marker)) then 1 else 0 end))'
    }
    hubble observe --since 2m --protocol http -o jsonpb | count_probe_flows
    # On the emitting node, with the same path and marker variables:
    sudo cat /var/run/cilium/hubble/events.log | count_probe_flows
    ```

3. Confirm the new file entry reaches Loki. In Grafana, set a time range
   after the rollout covering the probe; substitute the synthetic path
   and marker below. The first count must be positive and the second
   empty or zero. Missing samples do not verify redaction.

    ```logql
    sum(count_over_time({job="hubble"} |= "/hubble-<id>" | json method="flow.l7.http.method", url="flow.l7.http.url" | method="GET" | __error__="" [2m]))
    sum(count_over_time({job="hubble"} |= "/hubble-<id>" | json method="flow.l7.http.method", url="flow.l7.http.url" | method="GET" | url=~".*(\\?|query-<id>).*" | __error__="" [2m]))
    ```

4. Review pre-rollout access and retention separately: node exports and
   rotations, [Loki and its compactor](../platform/logging.md#storage),
   and any downstream copies or backups. Record the cutover, who can read
   each store, and expected expiry or approved remediation in #2069 without
   quoting historical URLs. Source redaction does not rewrite old records.

The public listener TLS option is tracked separately in
[#1919](https://github.com/JanWelker/homelab/issues/1919), gated on stable
Cilium 1.21 with [upstream listener TLS options][tls-options] and the
Renovate update.

[local-envoy]: https://docs.cilium.io/en/v1.20/network/servicemesh/gateway-api/gateway-api/#externaltrafficpolicy-for-loadbalancer-or-nodeport-services
[bgp-policy]: https://docs.cilium.io/en/v1.20/network/bgp-control-plane/bgp-control-plane-configuration/#externaltrafficpolicy-internaltrafficpolicy
[l2-policy]: https://docs.cilium.io/en/v1.20/network/l2-announcements/#limitations
[tls-options]: https://github.com/cilium/cilium/pull/50075
