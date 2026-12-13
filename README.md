# LAN Monitor 2.0

Monitor devices on a local IPv4 segment from a Linux host. LAN Monitor records device presence and offers a DOS-style web dashboard, with optional email alerts and reports over authenticated SMTP.

## What it records

- By default, the monitor checks one private IPv4 subnet of at most 256 addresses every 15 seconds. It uses MAC addresses to retain device identity across IP changes.
- SQLite stores the events and observed presence intervals. A device is marked absent by default on the first successful scan that receives no response from it. Use the scanner's `--offline-after` option to set a longer grace period.
- Both wired and wireless devices can appear if they share the monitored segment and answer ARP. Sleeping devices can miss probes. Presence intervals are estimates based on responses.

## Installation

The supplied service files require Linux, Python 3.11 or later, iproute2 with `ip` at `/usr/sbin/ip`, and systemd with credential support. Run these commands on the host connected to the LAN.

```sh
sudo install -d -m 0755 /opt/lan-monitor
sudo install -d -m 0700 /etc/lan-monitor
sudo install -m 0644 monitor.py mailer.py mail_content.py /opt/lan-monitor/
sudo install -m 0600 examples/monitor.env.example /etc/lan-monitor/monitor.env
sudo install -m 0600 examples/devices.example.json /etc/lan-monitor/devices.json
sudoedit /etc/lan-monitor/monitor.env /etc/lan-monitor/devices.json
sudo install -m 0644 lan-monitor.service lan-monitor-mail.service lan-monitor-mail.path lan-monitor-mail.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lan-monitor.service
```

In `monitor.env`, set the interface, subnet, and an always-on reference device on that segment, usually the gateway. A failed reference check pauses presence updates until observation resumes. Set `LAN_MONITOR_TIMEZONE` to an IANA timezone for report scheduling and display. The default is UTC.

`LAN_MONITOR_INTERVAL` sets the number of seconds between scans. `LAN_MONITOR_UNKNOWN_SILENCE` sets how many seconds an unlabeled MAC must go unseen before a return generates another alert. The example uses `15` and `300`, respectively.

In `/etc/lan-monitor/devices.json`, use MAC addresses as keys and device labels as values. A value can also be an object with a `name` and an optional `ip` hint. Replace the sample entries or start with an empty object. Dashboard edits to labels and scan settings are stored in SQLite and take precedence over these defaults. [Example device configuration](examples/devices.example.json)

## Status and history

```sh
sudo python3 /opt/lan-monitor/monitor.py status
sudo python3 /opt/lan-monitor/monitor.py events --limit 30
sudo python3 /opt/lan-monitor/monitor.py events --unknown-only
```

The CLI displays timestamps in UTC by default. To use the service timezone when running it manually, set `LAN_MONITOR_TIMEZONE` in the command environment. The database is stored in `/var/lib/lan-monitor/presence.sqlite3`.

## Web dashboard

The Overview shows labeled devices with presence indicators. Unknown devices that are online appear in red with their IP and MAC addresses. Detections shows alerts, Activity shows each device's hourly presence over the last 24 hours, and Log provides older events. Devices manages labels. Settings includes scan intervals, repeat alerts, and email status. The header displays an animated `SCANNING…` indicator during each network scan. The device list refreshes every five seconds.

Set `LAN_MONITOR_ADDRESS` to an address assigned to the host on the monitored subnet. The default `LAN_MONITOR_HTTP_PORT` is `80`; use another port if one is already in use. Install and start the dashboard after the monitor.

```sh
sudo install -d -m 0755 /opt/lan-monitor/dashboard
sudo install -m 0644 dashboard.py /opt/lan-monitor/
sudo install -m 0644 dashboard/index.html dashboard/style.css dashboard/dashboard.js \
  dashboard/press-start-2p.ttf dashboard/font-OFL.txt /opt/lan-monitor/dashboard/
sudo install -m 0644 lan-monitor-dashboard.service lan-monitor-dashboard-admin.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lan-monitor-dashboard.service
```

Open `http://<LAN_MONITOR_ADDRESS>/lan` from the monitored subnet. Include the port in the URL if you configured a non-default HTTP port. If you use a host firewall, allow the dashboard port only from the monitored subnet. Press Start 2P is served locally, with its license in `dashboard/font-OFL.txt`.

LAN visitors can view the dashboard by default. Set `LAN_MONITOR_LAN_EDITS=1` and restart the dashboard to let anyone who can open it edit labels and scan settings. For private management instead, start the Unix-socket service and forward it over SSH from your workstation.

```sh
sudo systemctl enable --now lan-monitor-dashboard-admin.service
```

```sh
ssh -NT -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:8791:/var/lib/lan-monitor/dashboard-admin.sock <user>@<monitor-host>
```

The SSH account needs access to the private socket. Open `http://127.0.0.1:8791/lan` on your workstation while forwarding is active. Removing a label preserves the device's history. Scan setting changes apply on the next pass.

## Email

Copy the SMTP example and edit the server, sender, and recipient. Port 587 with `starttls` and port 465 with `implicit` are supported when configured by the provider. If the SMTP username differs from the sender, set `username`.

```sh
sudo install -m 0600 examples/mail.toml.example /etc/lan-monitor/mail.toml
sudoedit /etc/lan-monitor/mail.toml
sudo sh -c 'umask 077; systemd-ask-password "SMTP application password" > /etc/lan-monitor/smtp-password'
sudo python3 /opt/lan-monitor/mailer.py --test
sudo systemctl enable --now lan-monitor-mail.path lan-monitor-mail.timer
```

After a scan finds an unlabeled MAC for the first time, the monitor wakes the mail service and queues a separate email for that MAC. An unlabeled MAC that returns after the configured silence period can trigger another email. The fallback timer checks the queue about every 15 seconds.

At 09:00 and 21:00 the mail service sends a 12-hour report only when the interval contains a first-ever observation of an unlabeled MAC. The weekly presence report is sent Sunday at 12:00. All report times follow the configured timezone.

The first mail run establishes a baseline from the existing event log. Email templates are in `mail_content.py`.

When upgrading an existing installation, copy the updated files and reload systemd. Restart the monitor first so it can migrate the SQLite journal, then restart any installed dashboard services and the mail timer, and enable the mail path unit.
