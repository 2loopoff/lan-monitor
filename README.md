# LAN Monitor 2.1

**Stable release**

See what’s on your local network, spot unfamiliar devices, and look back at when each device was there. LAN Monitor runs on a Linux host and keeps its history in SQLite. The DOS-style dashboard works from a browser on the same network.

![Overview with an active scan, an unlabeled device, and presence indicators for known devices](assets/overview.png)

*Screenshots use fictional devices and example addresses.*

## What’s new in 2.1

- **Live scan indicator.** The animated `SCANNING…` indicator appears while a network scan is running.
- **Faster offline detection.** By default, a device goes offline on the first successful scan that receives no response from it. Its next reply brings it back online.
- **Quicker dashboard updates.** The device list refreshes every five seconds. The default network scan interval is 15 seconds.

## Explore the dashboard

**Overview** gives known devices a name and a presence light. An unlabeled device appears in red with its IP and MAC addresses. **Detections** shows first sightings and returns that triggered an alert. **Log** keeps the broader connection history.

**Activity** shows one row per device, with hourly presence and total observed time over the last 24 hours.

![Activity with 24 hours of example device presence](assets/activity.png)

**Devices** manages labels and optional IP hints. **Settings** shows the scan interval, the repeat-alert delay, and email status.

<img src="assets/detections-mobile.png" alt="Detections tab on a phone showing example alerts" width="370">

## Install on Linux

The supplied service files use Python 3.11 or later, iproute2 with `ip` at `/usr/sbin/ip`, and systemd with credential support. Run the commands from the repository root on the host connected to the monitored network.

```sh
sudo install -d -m 0755 /opt/lan-monitor/dashboard
sudo install -d -m 0700 /etc/lan-monitor
sudo install -m 0644 monitor.py mailer.py mail_content.py dashboard.py /opt/lan-monitor/
sudo install -m 0644 dashboard/index.html dashboard/style.css dashboard/dashboard.js \
  dashboard/press-start-2p.ttf dashboard/font-OFL.txt /opt/lan-monitor/dashboard/
sudo install -m 0600 examples/monitor.env.example /etc/lan-monitor/monitor.env
sudo install -m 0600 examples/devices.example.json /etc/lan-monitor/devices.json
sudoedit /etc/lan-monitor/monitor.env /etc/lan-monitor/devices.json
sudo install -m 0644 lan-monitor.service lan-monitor-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lan-monitor.service lan-monitor-dashboard.service
```

In `monitor.env`, set the network interface, IPv4 subnet, an always-on reference device such as the gateway, and the dashboard’s bind address. Set an IANA timezone with `LAN_MONITOR_TIMEZONE` for timestamps and reports. The default is UTC.

Open `http://<LAN_MONITOR_ADDRESS>/lan` from the monitored subnet. Include the port in the URL if you set `LAN_MONITOR_HTTP_PORT` to a value other than 80.

### Device labels and scanning

| Setting | Default | What it controls |
| --- | --- | --- |
| `LAN_MONITOR_INTERVAL` | 15 seconds | Time between scans |
| `LAN_MONITOR_UNKNOWN_SILENCE` | 300 seconds | How long an unlabeled MAC must go unseen before its return can trigger another alert |
| `LAN_MONITOR_LAN_EDITS` | `0` | Set to `1` to let dashboard visitors manage labels and scan settings |

Use MAC addresses as keys in `devices.json`. Values can be labels or objects with a `name` and an optional `ip`. Settings and label edits saved in the dashboard take precedence over the file defaults. Removing a label preserves that device’s history.

The scanner covers one private IPv4 subnet of up to 256 addresses. Wired and wireless devices can appear if they share the segment and answer ARP. A failed reference check pauses presence updates. Sleeping devices can miss probes, so recorded durations are estimates. Set `--offline-after` on the scanner to allow a longer grace period.

### Private management

For SSH-based management, install and start the optional dashboard socket service on the monitor host.

```sh
sudo install -m 0644 lan-monitor-dashboard-admin.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lan-monitor-dashboard-admin.service
```

Forward the socket from a workstation using an SSH account with access to it, then open `http://127.0.0.1:8791/lan`.

```sh
ssh -NT -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:8791:/var/lib/lan-monitor/dashboard-admin.sock <user>@<monitor-host>
```

## Email alerts and reports

- **Immediate alert.** Each newly seen unlabeled MAC gets its own email. A return can trigger another alert after the configured absence interval.
- **New MAC digest.** The mailer checks at 09:00 and 21:00 and sends a digest when an unlabeled MAC was seen for the first time in that window.
- **Weekly activity.** A Sunday noon summary lists devices seen during the week and their observed time.

Report schedules follow the configured timezone. Use the supplied SMTP example, which supports authenticated SMTP with STARTTLS on port 587 or implicit TLS on port 465.

```sh
sudo install -m 0600 examples/mail.toml.example /etc/lan-monitor/mail.toml
sudoedit /etc/lan-monitor/mail.toml
sudo sh -c 'umask 077; systemd-ask-password "SMTP application password" > /etc/lan-monitor/smtp-password'
sudo install -m 0644 lan-monitor-mail.service lan-monitor-mail.path lan-monitor-mail.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo python3 /opt/lan-monitor/mailer.py --test
sudo systemctl enable --now lan-monitor-mail.path lan-monitor-mail.timer
```

The first mail run establishes a baseline from the existing log. The timer checks for queued messages about every 15 seconds.

## CLI and upgrades

```sh
sudo python3 /opt/lan-monitor/monitor.py status
sudo python3 /opt/lan-monitor/monitor.py events --limit 30
sudo python3 /opt/lan-monitor/monitor.py events --unknown-only
```

The SQLite database is stored at `/var/lib/lan-monitor/presence.sqlite3`. To upgrade, copy the updated program and dashboard files, then restart the monitor before restarting the enabled dashboard services. Keep your existing configuration and state when upgrading.

Press Start 2P is bundled with its license in `dashboard/font-OFL.txt`.
