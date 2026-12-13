#!/usr/bin/env python3
"""Record locally observable device presence on one Linux Ethernet segment."""

import argparse
from contextlib import closing
from datetime import datetime
import fcntl
from ipaddress import IPv4Address, IPv4Network
import json
import logging
import os
from pathlib import Path
import re
import socket
import sqlite3
import struct
import subprocess
import time
from zoneinfo import ZoneInfo


ETHERNET = struct.Struct("!6s6sH")
ARP = struct.Struct("!HHBBH6s4s6s4s")
ARP_TYPE = 0x0806
ARP_IPV4 = (1, 0x0800, 6, 4)
BROADCAST = b"\xff" * 6
PRIVATE_NETWORKS = tuple(IPv4Network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
DEFAULT_INTERVAL = 15
DEFAULT_OFFLINE_AFTER = 0
DEFAULT_STALE_AFTER = 60
DEFAULT_UNKNOWN_SILENCE = 300
SCAN_LOCK_SUFFIX = ".scan.lock"
TIME_ZONE = ZoneInfo(os.environ.get("LAN_MONITOR_TIMEZONE", "UTC"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS observation (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    observed_at REAL NOT NULL,
    continuous_since REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    mac TEXT PRIMARY KEY,
    ip TEXT NOT NULL,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    online INTEGER NOT NULL CHECK (online IN (0, 1))
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    observed_at REAL NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('appeared', 'disappeared')),
    mac TEXT NOT NULL REFERENCES devices(mac),
    ip TEXT NOT NULL,
    new_unknown INTEGER NOT NULL CHECK (new_unknown IN (0, 1)),
    urgent_unknown INTEGER NOT NULL DEFAULT 0 CHECK (urgent_unknown IN (0, 1))
);
CREATE INDEX IF NOT EXISTS events_by_mac ON events (mac, id);
CREATE TABLE IF NOT EXISTS presence_sessions (
    id INTEGER PRIMARY KEY,
    mac TEXT NOT NULL REFERENCES devices(mac),
    started_at REAL NOT NULL,
    last_seen REAL NOT NULL,
    is_open INTEGER NOT NULL CHECK (is_open IN (0, 1))
);
CREATE UNIQUE INDEX IF NOT EXISTS open_presence_by_mac ON presence_sessions (mac) WHERE is_open = 1;
CREATE INDEX IF NOT EXISTS presence_by_last_seen ON presence_sessions (last_seen);
CREATE TABLE IF NOT EXISTS device_labels (
    mac TEXT PRIMARY KEY,
    name TEXT,
    ip TEXT
);
CREATE TABLE IF NOT EXISTS scan_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    interval INTEGER NOT NULL,
    unknown_silence INTEGER NOT NULL
);
"""


def load_devices(path):
    devices = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(devices, dict):
        raise ValueError(f"Expected a MAC-to-name mapping in {path}")
    labels = {}
    hints = {}
    for mac, entry in devices.items():
        if not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac, re.IGNORECASE):
            raise ValueError(f"Invalid MAC address in {path}: {mac}")
        mac = mac.lower()
        label = entry.get("name") if isinstance(entry, dict) else entry
        if not isinstance(label, str) or not label.strip() or mac in labels:
            raise ValueError(f"Invalid or duplicate label for {mac} in {path}")
        labels[mac] = label.strip()
        if isinstance(entry, dict) and "ip" in entry:
            hints[mac] = IPv4Address(entry["ip"])
    return labels, hints


def known_devices(db, path):
    labels, hints = load_devices(path)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'device_labels'").fetchone():
        return labels, hints
    for mac, name, ip in db.execute("SELECT mac, name, ip FROM device_labels"):
        hints.pop(mac, None)
        if name is None:
            labels.pop(mac, None)
        else:
            labels[mac] = name
            if ip:
                hints[mac] = IPv4Address(ip)
    return labels, hints


def scan_settings(db, interval, unknown_silence):
    row = db.execute("SELECT interval, unknown_silence FROM scan_settings WHERE id = 1").fetchone()
    return tuple(row) if row else (interval, unknown_silence)


def reply_address(frame, own_mac, own_ip, requested):
    if len(frame) < ETHERNET.size + ARP.size:
        return None
    destination, source, eth_type = ETHERNET.unpack_from(frame)
    if eth_type != ARP_TYPE or destination != own_mac:
        return None
    hardware, protocol, mac_size, ip_size, operation, sender, ip, target_mac, target_ip = ARP.unpack_from(
        frame, ETHERNET.size
    )
    if (hardware, protocol, mac_size, ip_size, operation) != (*ARP_IPV4, 2):
        return None
    if (sender != source or sender[0] & 1 or sender in (bytes(6), own_mac)
            or target_mac != own_mac or target_ip != own_ip or ip not in requested):
        return None
    return sender.hex(":"), IPv4Address(ip)


def receive_replies(sock, duration, own_mac, own_ip, requested, replies):
    deadline = time.monotonic() + duration
    while (remaining := deadline - time.monotonic()) > 0:
        sock.settimeout(remaining)
        try:
            frame = sock.recv(2048)
        except TimeoutError:
            break
        reply = reply_address(frame, own_mac, own_ip, requested)
        if reply is not None:
            replies.add(reply)


def scan(interface, network, anchor, hints):
    config = subprocess.run(
        ["/usr/sbin/ip", "-j", "-4", "address", "show", "dev", interface],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=4,
    )
    addresses = json.loads(config.stdout)
    local_ip = next((
        IPv4Address(info["local"])
        for link in addresses if "LOWER_UP" in link.get("flags", [])
        for info in link.get("addr_info", [])
        if IPv4Address(info["local"]) in network
        and network.subnet_of(IPv4Network((info["local"], info["prefixlen"]), strict=False))
    ), None)
    if local_ip is None or local_ip == anchor:
        raise RuntimeError(f"{interface} has no usable local IPv4 address on {network}")

    local_bytes = local_ip.packed
    targets = [host.packed for host in network.hosts() if host != local_ip]
    requested = set(targets)
    priority = [(mac, ip.packed) for mac, ip in hints.items() if ip.packed in requested]
    replies = set()
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ARP_TYPE)) as sock:
        sock.bind((interface, ARP_TYPE))
        own_mac = sock.getsockname()[4]
        if len(own_mac) != 6:
            raise RuntimeError(f"{interface} is not an Ethernet interface")

        def send_request(destination, target_mac, target_ip):
            header = ETHERNET.pack(destination, own_mac, ARP_TYPE)
            payload = ARP.pack(*ARP_IPV4, 1, own_mac, local_bytes, target_mac, target_ip)
            sock.send((header + payload).ljust(60, b"\x00"))

        for mac, target in priority:
            target_mac = bytes.fromhex(mac.replace(":", ""))
            send_request(target_mac, target_mac, target)
        if priority:
            receive_replies(sock, 0.7, own_mac, local_bytes, requested, replies)

        for offset in range(0, len(targets), 4):
            for target in targets[offset:offset + 4]:
                send_request(BROADCAST, bytes(6), target)
            delay = 1 if offset + 4 >= len(targets) else 0.065
            receive_replies(sock, delay, own_mac, local_bytes, requested, replies)

        missed = [target for mac, target in priority if (mac, IPv4Address(target)) not in replies]
        for target in missed:
            send_request(BROADCAST, bytes(6), target)
        if missed:
            receive_replies(sock, 1, own_mac, local_bytes, requested, replies)

    if not any(ip == anchor for _, ip in replies):
        raise RuntimeError(f"No ARP reply from {anchor}; cannot confirm network coverage")
    seen = {}
    for mac, ip in replies:
        seen[mac] = min(seen.get(mac, ip), ip)
    seen[own_mac.hex(":")] = local_ip
    return {mac: str(ip) for mac, ip in seen.items()}


def initialize_database(db):
    db.executescript(SCHEMA)
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(events)")}
        if "urgent_unknown" not in columns:
            db.execute("ALTER TABLE events ADD COLUMN urgent_unknown INTEGER NOT NULL DEFAULT 0 CHECK (urgent_unknown IN (0, 1))")
            db.execute("UPDATE events SET urgent_unknown = 1 WHERE new_unknown = 1")
        db.execute("CREATE INDEX IF NOT EXISTS urgent_events_by_id ON events (id) WHERE urgent_unknown = 1")


def record_scan(db, seen, labels, timestamp, offline_after, max_gap, reset_coverage=False,
                unknown_silence=DEFAULT_UNKNOWN_SILENCE):
    alert_ready = False
    with db:
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT observed_at, continuous_since FROM observation WHERE id = 1").fetchone()
        continuous = previous and not reset_coverage and 0 <= timestamp - previous[0] <= max_gap
        continuous_since = previous[1] if continuous else timestamp
        if previous and not db.execute("SELECT 1 FROM presence_sessions LIMIT 1").fetchone():
            db.execute("""
                INSERT INTO presence_sessions (mac, started_at, last_seen, is_open)
                SELECT mac, started_at, last_seen, 0 FROM (
                    SELECT d.mac, d.last_seen, MAX(?, COALESCE((
                        SELECT observed_at FROM events
                        WHERE mac = d.mac AND kind = 'appeared' ORDER BY id DESC LIMIT 1
                    ), d.first_seen)) AS started_at FROM devices AS d
                ) WHERE last_seen >= started_at
                """, (previous[1],))
        expire_before = timestamp - offline_after if offline_after else None
        db.execute("""
            UPDATE presence_sessions SET is_open = 0
            WHERE is_open = 1 AND (? = 1 OR last_seen <= ?)
            """, (int(not continuous), expire_before))

        devices = {row[0]: row[1:] for row in db.execute("SELECT mac, ip, last_seen, online FROM devices")}
        for mac, ip in sorted(seen.items()):
            existing = devices.get(mac)
            first_unknown = existing is None and mac not in labels
            returned_unknown = (existing is not None and mac not in labels
                                and timestamp - max(existing[1], continuous_since) >= unknown_silence)
            urgent = first_unknown or returned_unknown
            db.execute("""
                INSERT INTO devices VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(mac) DO UPDATE SET ip = excluded.ip, last_seen = excluded.last_seen, online = 1
                """, (mac, ip, timestamp, timestamp))
            db.execute("""
                INSERT INTO presence_sessions (mac, started_at, last_seen, is_open) VALUES (?, ?, ?, 1)
                ON CONFLICT(mac) WHERE is_open = 1 DO UPDATE SET last_seen = excluded.last_seen
                """, (mac, timestamp, timestamp))
            if existing is None or not existing[2] or urgent:
                db.execute("""
                    INSERT INTO events (observed_at, kind, mac, ip, new_unknown, urgent_unknown)
                    VALUES (?, 'appeared', ?, ?, ?, ?)
                    """, (timestamp, mac, ip, int(first_unknown), int(urgent)))
            alert_ready |= urgent

        for mac, (ip, last_seen, online) in devices.items():
            absence = timestamp - max(last_seen, continuous_since)
            if online and mac not in seen and absence >= offline_after:
                db.execute("UPDATE devices SET online = 0 WHERE mac = ?", (mac,))
                db.execute("UPDATE presence_sessions SET is_open = 0 WHERE mac = ? AND is_open = 1", (mac,))
                db.execute("INSERT INTO events (observed_at, kind, mac, ip, new_unknown) VALUES (?, 'disappeared', ?, ?, 0)",
                           (timestamp, mac, ip))

        db.execute("INSERT OR REPLACE INTO observation VALUES (1, ?, ?)", (timestamp, continuous_since))
    return alert_ready


def run(args):
    load_devices(args.labels)
    if args.network.prefixlen < 24 or not any(args.network.subnet_of(block) for block in PRIVATE_NETWORKS):
        raise ValueError("Choose one private IPv4 subnet of at most 256 addresses")
    if args.anchor not in args.network.hosts():
        raise ValueError("The reference host must be a usable address in the selected subnet")
    if args.interval < 5 or (args.offline_after != 0 and args.offline_after < 2 * args.interval):
        raise ValueError("Use an interval of at least five seconds and an absence threshold of zero or at least two intervals")
    if args.unknown_silence <= 0:
        raise ValueError("The repeat-alert silence must be positive")

    args.db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    alert_marker = args.db.parent / "alert-ready"
    with args.db.with_suffix(".lock").open("a") as lock, closing(sqlite3.connect(args.db)) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        initialize_database(db)
        if not alert_marker.exists():
            try:
                alert_marker.touch()
            except OSError as error:
                logging.warning("Unable to initialize the mail trigger: %s", error)
        interrupted = True
        last_error = None
        while True:
            started = time.monotonic()
            interval, unknown_silence = scan_settings(db, args.interval, args.unknown_silence)
            try:
                labels, hints = known_devices(db, args.labels)
                hints.update({mac: IPv4Address(ip) for mac, ip in db.execute("SELECT mac, ip FROM devices") if mac in labels})
                with args.db.with_suffix(SCAN_LOCK_SUFFIX).open("a") as scan_lock:
                    fcntl.flock(scan_lock, fcntl.LOCK_EX)
                    seen = scan(args.interface, args.network, args.anchor, hints)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                message = str(error)
                if message != last_error:
                    logging.warning("Observation failed: %s", message)
                last_error = message
                interrupted = True
            else:
                observed_at = time.time()
                offline_after = max(args.offline_after, 2 * interval) if args.offline_after else 0
                if record_scan(db, seen, labels, observed_at, offline_after, 2 * interval,
                               interrupted, unknown_silence):
                    try:
                        alert_marker.write_text(f"{observed_at}\n", encoding="ascii")
                    except OSError as error:
                        logging.warning("Unable to wake the mail service: %s", error)
                if interrupted:
                    logging.info("Observation available on %s; %d devices seen", args.interface, len(seen))
                interrupted = False
                last_error = None
            time.sleep(max(0, interval - (time.monotonic() - started)))


def formatted_time(timestamp):
    return datetime.fromtimestamp(timestamp, TIME_ZONE).isoformat(timespec="seconds") if timestamp is not None else None


def status(db, labels, stale_after):
    observation = db.execute("SELECT observed_at, continuous_since FROM observation WHERE id = 1").fetchone()
    observed_at = observation["observed_at"] if observation else None
    continuous_since = observation["continuous_since"] if observation else None
    fresh = observed_at is not None and 0 <= time.time() - observed_at <= stale_after
    devices = []
    seen_macs = set()
    for row in db.execute("SELECT * FROM devices"):
        device = dict(row)
        mac = device["mac"]
        seen_macs.add(mac)
        was_online = device.pop("online")
        device["name"] = labels.get(mac)
        device["first_seen"] = formatted_time(device["first_seen"])
        device["last_seen"] = formatted_time(device["last_seen"])
        if not fresh or (was_online and row["last_seen"] < continuous_since):
            device["state"] = "unknown"
        else:
            device["state"] = "online" if was_online else "offline"
        devices.append(device)

    for mac in labels.keys() - seen_macs:
        devices.append({"mac": mac, "name": labels[mac], "ip": None, "first_seen": None,
                        "last_seen": None, "state": "not_observed"})
    devices.sort(key=lambda device: int(IPv4Address(device["ip"])) if device["ip"] else 2**32)
    return {"last_scan": formatted_time(observed_at), "scan_fresh": fresh, "devices": devices}


def events(db, labels, args, *, before_id=None, unlabeled_alerts_only=False):
    urgent_filter = "AND urgent_unknown = 1" if unlabeled_alerts_only else ""
    order = "ASC" if args.after_id is not None else "DESC"
    rows = db.execute(f"""
        SELECT * FROM events
        WHERE (? IS NULL OR mac = ?) AND (? = 0 OR new_unknown = 1) AND (? IS NULL OR id > ?)
          AND (? IS NULL OR id < ?)
          {urgent_filter}
        ORDER BY id {order}
        LIMIT ?
        """, (args.mac, args.mac, int(args.unknown_only), args.after_id, args.after_id,
              before_id, before_id, -1 if unlabeled_alerts_only else args.limit))
    result = []
    for row in rows:
        if unlabeled_alerts_only and row["mac"] in labels:
            continue
        event = dict(row)
        event["observed_at"] = formatted_time(event["observed_at"])
        event["name"] = labels.get(event["mac"])
        event["new_unknown"] = bool(event["new_unknown"])
        event["urgent_unknown"] = bool(event.get("urgent_unknown", event["new_unknown"]))
        result.append(event)
        if len(result) >= args.limit:
            break
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("/var/lib/lan-monitor/presence.sqlite3"))
    parser.add_argument("--labels", type=Path, default=Path(os.environ.get("CREDENTIALS_DIRECTORY", "/etc/lan-monitor")) / "devices.json")
    commands = parser.add_subparsers(dest="command", required=True)
    monitor = commands.add_parser("run")
    monitor.add_argument("--interface", required=True)
    monitor.add_argument("--network", required=True, type=IPv4Network)
    monitor.add_argument("--anchor", required=True, type=IPv4Address)
    monitor.add_argument("--interval", type=int, default=DEFAULT_INTERVAL)
    monitor.add_argument("--offline-after", type=int, default=DEFAULT_OFFLINE_AFTER,
                         help="Seconds without a response before marking offline (0: first missed scan)")
    monitor.add_argument("--unknown-silence", type=int, default=DEFAULT_UNKNOWN_SILENCE,
                         help="Seconds since the last observation before an unlabeled MAC can alert again")
    current = commands.add_parser("status")
    current.add_argument("--stale-after", type=int, default=DEFAULT_STALE_AFTER)
    history = commands.add_parser("events")
    history.add_argument("--mac", type=str.lower)
    history.add_argument("--unknown-only", action="store_true")
    history.add_argument("--after-id", type=int)
    history.add_argument("--limit", type=int, default=50)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    try:
        if args.command == "run":
            run(args)
            return
        if args.command == "events" and (args.limit < 1 or (args.after_id is not None and args.after_id < 0)):
            parser.error("--limit must be positive and --after-id must be nonnegative")
        if args.command == "status" and args.stale_after < 0:
            parser.error("--stale-after must be nonnegative")
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            labels, _ = known_devices(db, args.labels)
            result = status(db, labels, args.stale_after) if args.command == "status" else events(db, labels, args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f"lan-monitor: {error}\n")


if __name__ == "__main__":
    main()
