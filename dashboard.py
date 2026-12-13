#!/usr/bin/env python3
"""Serve the LAN dashboard and its private management socket."""

import argparse
from contextlib import closing
import fcntl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Network
import json
import os
from pathlib import Path
import re
from socketserver import ThreadingUnixStreamServer
import sqlite3
import time
import tomllib
from urllib.parse import parse_qs

from mailer import presence_sessions
from monitor import DEFAULT_STALE_AFTER, SCAN_LOCK_SUFFIX, TIME_ZONE, events, formatted_time, known_devices, scan_settings, status


ASSETS = {
    "/lan": ("index.html", "text/html; charset=utf-8"),
    "/lan/": ("index.html", "text/html; charset=utf-8"),
    "/lan/style.css": ("style.css", "text/css; charset=utf-8"),
    "/lan/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/lan/press-start-2p.ttf": ("press-start-2p.ttf", "font/ttf"),
    "/lan/font-OFL.txt": ("font-OFL.txt", "text/plain; charset=utf-8"),
}
PAGE_SIZE = 30
HOUR = 3600
ACTIVITY_HOURS = 24


def open_readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    return db


def scan_in_progress(db_path):
    try:
        with db_path.with_suffix(SCAN_LOCK_SUFFIX).open("rb") as scan_lock:
            fcntl.flock(scan_lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except FileNotFoundError:
        pass
    return False


def mail_status(server):
    cursor_path = server.db_path.with_name("mail-delivery.sqlite3")
    if not cursor_path.exists():
        return {"configured": False}
    with closing(open_readonly(cursor_path)) as db:
        row = db.execute("SELECT last_digest_end, last_weekly_end FROM schedule WHERE id = 1").fetchone()
    result = {"configured": row is not None}
    if row:
        result.update(last_digest_check=formatted_time(row[0]), last_weekly_check=formatted_time(row[1]))
    if server.admin and server.mail_path.is_file():
        with server.mail_path.open("rb") as file:
            result["recipient"] = tomllib.load(file).get("recipient")
    return result


def activity_snapshot(db, labels, end):
    start = end - ACTIVITY_HOURS * HOUR
    by_mac = presence_sessions(db, start, end)
    rows = []
    for mac in labels.keys() | by_mac.keys():
        seconds = [0.0] * ACTIVITY_HOURS
        seen = [False] * ACTIVITY_HOURS
        for first, last in by_mac.get(mac, []):
            first_slot = int((first - start) // HOUR)
            last_slot = min(int((last - start) // HOUR), ACTIVITY_HOURS - 1)
            for slot in range(first_slot, last_slot + 1):
                lower = start + slot * HOUR
                upper = lower + HOUR
                seconds[slot] += max(0, min(last, upper) - max(first, lower))
                seen[slot] = True
        name = labels.get(mac)
        rows.append({"mac": mac, "name": name, "seconds": [int(value) for value in seconds],
                     "seen": seen, "total": int(sum(seconds))})
    rows.sort(key=lambda row: (row["name"] is None, (row["name"] or row["mac"]).casefold()))
    return {"boundaries": [formatted_time(start + index * HOUR) for index in range(ACTIVITY_HOURS + 1)],
            "devices": rows}


def snapshot(server, before, include_activity):
    query = argparse.Namespace(limit=PAGE_SIZE + 1, mac=None, unknown_only=False, after_id=None)
    alert_query = argparse.Namespace(limit=PAGE_SIZE, mac=None, unknown_only=False, after_id=None)
    with closing(open_readonly(server.db_path)) as db:
        db.execute("BEGIN")
        labels, hints = known_devices(db, server.label_path)
        current = status(db, labels, DEFAULT_STALE_AFTER)
        history = events(db, labels, query, before_id=before)
        current["detections"] = events(db, labels, alert_query, unlabeled_alerts_only=True)
        interval, silence = scan_settings(db, server.interval, server.silence)
        if include_activity:
            current["activity"] = activity_snapshot(db, labels, time.time())

    current["known"] = [{"mac": mac, "name": name, "ip": str(hints[mac]) if mac in hints else ""}
                        for mac, name in sorted(labels.items(), key=lambda item: item[1].casefold())]
    current["timezone"] = TIME_ZONE.key
    current["settings"] = {"interval": interval, "unknown_silence": silence}
    current["admin"] = server.can_manage
    current["mail"] = mail_status(server)
    current["overview"] = [dict(device, ip=device["ip"] or str(hints.get(device["mac"], "")))
                           for device in current["devices"] if device["name"]]
    current["devices"] = [device for device in current["devices"] if device["state"] == "online"]
    current["journal"] = history[:PAGE_SIZE]
    current["older_before"] = history[PAGE_SIZE - 1]["id"] if len(history) > PAGE_SIZE else None
    return current


class Handler(BaseHTTPRequestHandler):
    def address_string(self):
        return "local" if self.server.admin else super().address_string()

    def allowed(self):
        if self.headers.get("Host", "").lower() not in self.server.hosts:
            return False
        return self.server.admin or IPv4Address(self.client_address[0]) in self.server.network

    def reply(self, code, body, content_type="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json_reply(self, code, payload):
        self.reply(code, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        if not self.allowed():
            self.reply(403, b"Forbidden")
            return

        path, _, query = self.path.partition("?")
        if path in self.server.assets:
            body, content_type = self.server.assets[path]
            self.reply(200, body, content_type)
            return
        if path == "/lan/api/scan":
            try:
                scanning = scan_in_progress(self.server.db_path)
            except OSError:
                self.reply(503, b"Scan status unavailable")
                return
            self.json_reply(200, {"scanning": scanning})
            return
        if path != "/lan/api":
            self.reply(404, b"Not found")
            return

        try:
            params = parse_qs(query, keep_blank_values=True, max_num_fields=2)
            if params.keys() - {"before", "activity"} or params.get("activity", ["1"]) != ["1"]:
                raise ValueError("Invalid query")
            before = None
            if "before" in params:
                raw, = params["before"]
                if not raw.isascii() or not raw.isdecimal() or len(raw) > 19:
                    raise ValueError("Invalid cursor")
                before = int(raw)
                if not 0 < before <= 2**63 - 1:
                    raise ValueError("Invalid cursor")
        except (KeyError, ValueError):
            self.reply(400, b"Invalid journal cursor")
            return

        try:
            result = snapshot(self.server, before, "activity" in params)
        except (OSError, sqlite3.Error, ValueError) as error:
            self.log_error("Dashboard data unavailable: %s", error)
            self.reply(503, b"Dashboard data unavailable")
            return
        self.json_reply(200, result)

    do_HEAD = do_GET

    def do_POST(self):
        host = self.headers.get("Host", "").lower()
        if not self.server.can_manage or not self.allowed() or self.headers.get_all("Origin") != [f"http://{host}"]:
            self.json_reply(403, {"error": "Changes are not allowed from this address."})
            return
        if self.path not in ("/lan/api/settings", "/lan/api/devices"):
            self.json_reply(404, {"error": "Page not found."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 8192 or self.headers.get_content_type() != "application/json":
                raise ValueError("Invalid request.")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("Invalid data.")
            with closing(sqlite3.connect(self.server.db_path, timeout=3)) as db, db:
                if self.path == "/lan/api/settings":
                    save_settings(db, data)
                else:
                    save_device(db, data, self.server.network)
        except (ValueError, KeyError) as error:
            self.json_reply(400, {"error": str(error)})
            return
        except sqlite3.Error as error:
            self.log_error("Dashboard update failed: %s", error)
            self.json_reply(503, {"error": "Could not save your changes. Try again."})
            return
        self.json_reply(200, {"saved": True})

    def log_request(self, code="-", size="-"):
        pass


def save_settings(db, data):
    interval, silence = data.get("interval"), data.get("unknown_silence")
    if type(interval) is not int or not 5 <= interval <= 60:
        raise ValueError("The scan interval must be between 5 and 60 seconds.")
    if type(silence) is not int or not 1 <= silence <= 2**31 - 1:
        raise ValueError("Enter a positive number of seconds before a repeat alert.")
    db.execute("INSERT OR REPLACE INTO scan_settings VALUES (1, ?, ?)", (interval, silence))


def save_device(db, data, network):
    mac = data.get("mac")
    if not isinstance(mac, str) or not re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac, re.IGNORECASE):
        raise ValueError("Enter a MAC address in the format 00:11:22:33:44:55.")
    action = data.get("action")
    if action == "remove":
        name, ip = None, None
    elif action == "save":
        name, ip = data.get("name"), data.get("ip", "")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80 or not name.strip().isprintable():
            raise ValueError("Enter a device name of up to 80 characters.")
        if not isinstance(ip, str):
            raise ValueError("Enter an IPv4 address or leave the field blank.")
        ip = ip.strip()
        if ip and IPv4Address(ip) not in network:
            raise ValueError("The IP address must be in the monitored subnet.")
        name = name.strip()
    else:
        raise ValueError("Unsupported device action.")
    db.execute("INSERT OR REPLACE INTO device_labels VALUES (?, ?, ?)", (mac.lower(), name, ip or None))


class SocketTimeout:
    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address


class DashboardServer(SocketTimeout, ThreadingHTTPServer):
    pass


class AdminServer(SocketTimeout, ThreadingUnixStreamServer):
    daemon_threads = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bind", type=IPv4Address)
    mode.add_argument("--admin-socket", type=Path)
    parser.add_argument("--allow-lan-edits", action="store_true", default=os.environ.get("LAN_MONITOR_LAN_EDITS") == "1",
                        help="Allow any LAN dashboard visitor to manage devices and scan settings")
    parser.add_argument("--admin-host", default="127.0.0.1:8791")
    parser.add_argument("--lan", required=True, type=IPv4Network)
    parser.add_argument("--port", type=int, default=80)
    parser.add_argument("--host", action="append", default=[])
    parser.add_argument("--db", type=Path, default=Path("/var/lib/lan-monitor/presence.sqlite3"))
    parser.add_argument("--labels", type=Path, default=Path(os.environ.get("CREDENTIALS_DIRECTORY", "/etc/lan-monitor")) / "devices.json")
    args = parser.parse_args()
    if args.bind is not None and (args.bind not in args.lan or args.bind.is_unspecified):
        parser.error("The bind address must be an IPv4 address on the dashboard subnet")

    directory = Path(__file__).with_name("dashboard")
    assets = {route: ((directory / name).read_bytes(), content_type)
              for route, (name, content_type) in ASSETS.items()}
    if args.admin_socket:
        if args.admin_socket.is_socket():
            args.admin_socket.unlink()
        service = AdminServer(str(args.admin_socket), Handler)
        args.admin_socket.chmod(0o600)
        hosts = {args.admin_host}
    else:
        service = DashboardServer((str(args.bind), args.port), Handler)
        names = {str(args.bind), *(name.lower() for name in args.host)}
        hosts = {f"{name}:{args.port}" for name in names} | (names if args.port == 80 else set())
    with service as server:
        server.admin = args.admin_socket is not None
        server.can_manage = server.admin or args.allow_lan_edits
        server.network = args.lan
        server.hosts = hosts
        server.db_path = args.db
        server.label_path = args.labels
        server.mail_path = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/etc/lan-monitor")) / "mail.toml"
        server.interval = int(os.environ.get("LAN_MONITOR_INTERVAL", "15"))
        server.silence = int(os.environ.get("LAN_MONITOR_UNKNOWN_SILENCE", "300"))
        server.assets = assets
        server.serve_forever()


if __name__ == "__main__":
    main()
