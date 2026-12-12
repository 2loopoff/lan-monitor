# LAN Monitor

Monitor devices on a local IPv4 segment from a Linux host. The monitor records named and unnamed devices, their most recent responses, and a history of when they were seen. Optional email alerts and reports run through an authenticated SMTP service.

## What it records

- The monitor checks one private IPv4 subnet of at most 256 addresses every 20 seconds. It uses MAC addresses to retain device identity across IP changes.
- SQLite stores the events and observed presence intervals. A device is marked absent after two minutes without a response during continuous monitoring.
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
sudo install -m 0644 lan-monitor.service lan-monitor-mail.service lan-monitor-mail.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now lan-monitor.service
```

In `monitor.env`, set the interface, subnet, and an always-on reference device on that segment, usually the gateway. A failed reference check pauses presence updates until observation resumes. Set `LAN_MONITOR_TIMEZONE` to an IANA timezone for report scheduling and display. The default is UTC.

In `devices.json`, replace the example MAC addresses and labels with your own, or start with an empty object. An optional `ip` field lets the monitor try that address first. Restart `lan-monitor.service` after changing the monitor configuration or labels.

## Status and history

```sh
sudo python3 /opt/lan-monitor/monitor.py status
sudo python3 /opt/lan-monitor/monitor.py events --limit 30
sudo python3 /opt/lan-monitor/monitor.py events --unknown-only
```

The CLI displays timestamps in UTC by default. To use the service timezone when running it manually, set `LAN_MONITOR_TIMEZONE` in the command environment. The database is stored in `/var/lib/lan-monitor/presence.sqlite3`.

## Email

Copy the SMTP example and edit the server, sender, and recipient. Port 587 with `starttls` and port 465 with `implicit` are supported when configured by the provider. If the SMTP username differs from the sender, set `username`.

```sh
sudo install -m 0600 examples/mail.toml.example /etc/lan-monitor/mail.toml
sudoedit /etc/lan-monitor/mail.toml
sudo sh -c 'umask 077; systemd-ask-password "SMTP application password" > /etc/lan-monitor/smtp-password'
sudo python3 /opt/lan-monitor/mailer.py --test
sudo systemctl enable --now lan-monitor-mail.timer
```

The timer checks the journal about every 30 seconds. It sends at most one urgent email per hour and batches any additional new addresses. Repeated appearances of the same MAC stay in the journal. At 09:00 and 21:00 it sends a 12-hour report only when the interval contains a newly observed, unlabeled MAC. The weekly presence report is sent Sunday at 12:00. All report times follow the configured timezone.

The first mail run establishes a baseline from the existing event log. Email templates are in `mail_content.py`.
