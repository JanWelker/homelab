---
description: "Check the cluster, NAS backup freshness and Alertmanager mail from outside Kubernetes and Ceph."
---

# Independent monitoring

Opt in to an external dead man's switch, such as [Healthchecks.io](https://healthchecks.io/docs/).
Run the probes on a LAN host outside Kubernetes and Ceph. Run the receiver
and its notification channel away from the homelab and its SMTP account.
Nothing starts until an operator configures it.

## External probes

1. Create separate simple checks for the API, one public HTTPS endpoint, one
   internal HTTPS endpoint and the NAS. Set each to a 5-minute period and
   5-minute grace. Enable down and recovery notifications on the independent
   channel; leave reminders off.
2. On the probe host, install `scripts/independent-monitor.py` and Python
   3.11 or newer. Save `checks.toml` locally with mode `0600`. Replace each
   `CHECK_*` with that check's UUID from its **success** URL. Use an API VIP
   or endpoint name on the API certificate, and copy only the public cluster
   CA. Use HTTPS paths that return 200 directly; redirects fail and no
   kubeconfig or application login is used.

    ```toml
    [https.api]
    url = "https://api.example.net:6443/readyz"
    ca_file = "/etc/independent-monitor/cluster-ca.pem"
    ping_url = "https://hc-ping.com/CHECK_API"

    [https.public]
    url = "https://public.example.net/health"
    ping_url = "https://hc-ping.com/CHECK_PUBLIC"

    [https.internal]
    url = "https://internal.example.net/health"
    ping_url = "https://hc-ping.com/CHECK_INTERNAL"

    [backup]
    marker = "/mnt/nas-verification/verified-at"
    max_age_hours = 36
    ping_url = "https://hc-ping.com/CHECK_NAS"
    ```

3. Make the NAS marker directory available read-only to the probe user. On
   the NAS, advance `verified-at` only after verifying the off-cluster copy:
   confirm the [pull](backups.md#setting-up-the-truenas-pull) succeeded and
   verify the expected new artifacts in the retained snapshot against the
   source generation's manifest or checksums. Publish the generation's UTC
   timestamp (oldest required backup if they differ) as one line `YYYY-MM-DDTHH:MM:SSZ`.
   Atomically rename a temporary file in the same directory over the marker.
   Leave it untouched on partial, failed or unverified pulls. Use the
   timestamp from the backup evidence; rechecking an old generation or
   taking a new snapshot of it does not make it newer.
4. Run once by hand and confirm every check has received a success; new checks
   are not armed until their first success. Schedule the same invocation
   every five minutes. Example Linux crontab (the lock prevents overlapping
   runs if the NAS mount stalls):

    ```cron
    */5 * * * * flock -n "$HOME/.independent-monitor.lock" timeout -k 5s 60s python3 /opt/independent-monitor.py /etc/independent-monitor/checks.toml 2>&1 | logger -t independent-monitor
    ```

    A failing probe skips only its own ping. Missing, malformed, stale or
    future-dated NAS timestamps fail; file modification time is irrelevant.

## Alertmanager delivery heartbeat

1. Create a separate [email-ping check](https://healthchecks.io/docs/email/):
   30-minute period, 15-minute grace, down and recovery notifications to
   the independent channel. Set the success keyword to
   `Homelab Watchdog heartbeat` and ignore unmatched mail. Keep its ping
   address private.
2. Once the receiver is ready, add `watchdog_to` to the existing
   `kv/monitoring/smtp` entry, preserving the mail settings. In
   `payload/platform/monitoring/alertmanager-config.yaml` add this ESO
   `spec.data` item through Git:

    ```yaml
    - secretKey: watchdog_to
      remoteRef:
        key: monitoring/smtp
        property: watchdog_to
    ```

3. In the same change, replace the `Watchdog`-to-`null` child under
   `route.routes` with this route and add the receiver under `receivers` in
   the `alertmanager.yaml` template. Keep the regular mail routes unchanged.

    ```yaml
    # route.routes item
    - receiver: watchdog-heartbeat
      matchers:
        - alertname = "Watchdog"
      group_by: ["alertname"]
      group_interval: 5m
      repeat_interval: 30m

    # receivers item
    - name: watchdog-heartbeat
      email_configs:
        - to: {{ .watchdog_to | toJson }}
          send_resolved: false
          headers:
            Subject: "Homelab Watchdog heartbeat"
          html: "Watchdog firing."
    ```

    The continuously firing Prometheus rule now mails through the existing
    Alertmanager SMTP relay. Only receipt at the external check resets its
    deadline. Periodic mail goes to the check, not an operator's inbox.

## Failure drill

1. Confirm the first heartbeat in the receiver's event history and the next
   one at the configured repeat interval. Confirm all probe checks are up.
2. Point one probe at a known 503 on the test host; leave the other probes
   running. Confirm that check goes down and the independent channel gets
   one notification. Restore the URL and confirm one recovery. Repeat with
   a stale timestamp in a test copy of `verified-at`.
3. In an approved test window, temporarily revert the `Watchdog` route to
   `null` through Git. Confirm no heartbeat mail arrives and that expiry
   triggers an independent down notification. Restore the route and confirm
   a new receipt and recovery. Do not simulate expiry by pausing the
   receiver; it must remain active.

| Check | Detection with these settings |
| --- | --- |
| API, HTTPS and NAS | 10 minutes from the last success, usually 5–10 minutes after failure or crossing the NAS age limit |
| Watchdog mail | 45 minutes from the last receipt, usually 15–45 minutes after delivery breaks |

Add scheduler and notification latency to those windows. The LAN probe shares
the site's power, routing and DNS; the NAS freshness check also needs the
NAS, its verifier and accurate clocks. A LAN or internet outage can expire
several checks at once. The mail heartbeat covers message delivery to the
receiver, not filtering at the normal inbox, Loki rule evaluation or every
alert route. A fresh marker does not replace a restore drill.
