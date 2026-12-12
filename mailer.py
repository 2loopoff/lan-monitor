#!/usr/bin/env python3
"""Send new-device alerts, weekly presence reports and twice-daily new-address reports."""

import argparse
from contextlib import closing, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid
import fcntl
import hashlib
import os
from pathlib import Path
import smtplib
import sqlite3
import ssl
import sys
import time
import tomllib

from mail_content import alert_content, digest_content, render
from monitor import TIME_ZONE, load_devices


ALERT_INTERVAL = 3600
DIGEST_PERIOD = timedelta(hours=12)
WEEKLY_PERIOD = timedelta(weeks=1)


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    tls: str
    sender: str
    recipient: str
    username: str


def mailbox(value):
    address = Address(addr_spec=value)
    if not address.username or not address.domain:
        raise ValueError("An email address with a domain is required")
    return address.addr_spec


def load_settings(path):
    with path.open("rb") as config:
        values = tomllib.load(config)
    tls = values.get("tls", "implicit")
    if tls not in ("implicit", "starttls"):
        raise ValueError('tls must be "implicit" or "starttls"')
    port = values.get("port", 465 if tls == "implicit" else 587)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid SMTP port")
    host = values["host"]
    if not isinstance(host, str) or not host or any(char.isspace() for char in host):
        raise ValueError("Invalid SMTP host")
    sender = mailbox(values["sender"])
    recipient = mailbox(values["recipient"])
    username = values.get("username", sender)
    if not isinstance(username, str) or not username.strip():
        raise ValueError("A SMTP username is required")
    return Settings(host, port, tls, sender, recipient, username)


def build_message(settings, content=None, *, identity=None, example=False):
    message = EmailMessage(policy=SMTP.clone(cte_type="7bit"))
    message["From"] = settings.sender
    message["To"] = settings.recipient
    message["Date"] = format_datetime(datetime.now(timezone.utc))
    domain = settings.sender.rsplit("@", 1)[1]
    if content is None:
        message["Subject"] = "Проверка уведомлений монитора домашней сети"
        message["Message-ID"] = make_msgid(domain=domain)
        message.set_content("Тестовое письмо от монитора локальной сети.")
        return message

    if identity is None:
        message["Message-ID"] = make_msgid(domain=domain)
    else:
        digest = hashlib.sha256(f"{settings.recipient}|{identity}".encode()).hexdigest()[:32]
        message["Message-ID"] = f"<lan-monitor.{digest}@{domain}>"
    message["Subject"] = f"[Пример] {content.subject}" if example else content.subject
    plain, html = render(content, example)
    message.set_content(plain)
    message.add_alternative(html, subtype="html")
    return message


def send_message(settings, password, message):
    context = ssl.create_default_context()
    if settings.tls == "implicit":
        smtp = smtplib.SMTP_SSL(settings.host, settings.port, timeout=8, context=context)
    else:
        smtp = smtplib.SMTP(settings.host, settings.port, timeout=8)
    with closing(smtp):
        if settings.tls == "starttls":
            smtp.starttls(context=context)
        smtp.login(settings.username, password)
        smtp.send_message(message)
        with suppress(OSError):
            smtp.quit()


def digest_boundary(timestamp):
    moment = datetime.fromtimestamp(timestamp, TIME_ZONE)
    morning = moment.replace(hour=9, minute=0, second=0, microsecond=0)
    evening = morning + timedelta(hours=12)
    if moment >= evening:
        return int(evening.timestamp())
    if moment >= morning:
        return int(morning.timestamp())
    return int((morning - timedelta(hours=12)).timestamp())


def weekly_boundary(timestamp):
    moment = datetime.fromtimestamp(timestamp, TIME_ZONE)
    boundary = moment.replace(hour=12, minute=0, second=0, microsecond=0)
    boundary -= timedelta(days=(moment.weekday() + 1) % 7)
    if moment < boundary:
        boundary -= timedelta(weeks=1)
    return int(boundary.timestamp())


def shift_window(timestamp, delta):
    return int((datetime.fromtimestamp(timestamp, TIME_ZONE) + delta).timestamp())


def presence_sessions(db, start, end):
    rows = db.execute("""
        SELECT mac, started_at, last_seen FROM presence_sessions
        WHERE last_seen >= ? AND started_at < ? ORDER BY mac, started_at, id
        """, (start, end))
    by_mac = {}
    for mac, first, last in rows:
        sessions = by_mac.setdefault(mac, [])
        first = max(first, start)
        last = min(last, end)
        if sessions and first <= sessions[-1][1]:
            sessions[-1] = (sessions[-1][0], max(sessions[-1][1], last))
        else:
            sessions.append((first, last))
    return by_mac


def deliver_alert(events_db, state, settings, password, now, last_event, last_attempt):
    if last_attempt is not None and now - last_attempt < ALERT_INTERVAL:
        return
    pending = events_db.execute("""
        SELECT id, observed_at, ip, mac FROM events
        WHERE id > ? AND new_unknown = 1 ORDER BY id
        """, (last_event,)).fetchall()
    if not pending:
        return

    first, last = pending[0], pending[-1]
    identity = f"alert:{first[0]}:{first[1]}:{last[0]}"
    message = build_message(settings, alert_content(pending), identity=identity)
    # Reserve the slot before SMTP so a crash after acceptance cannot send again in this hour.
    with state:
        state.execute("UPDATE schedule SET last_alert_attempt = ? WHERE id = 1", (now,))
    send_message(settings, password, message)
    with state:
        state.execute("UPDATE cursor SET last_event = ? WHERE id = 1", (last[0],))
        state.execute("UPDATE schedule SET last_alert_attempt = ? WHERE id = 1", (time.time(),))
    print(f"SMTP accepted one alert for {len(pending)} device(s), through event {last[0]}", flush=True)


def deliver_unknown_digest(events_db, state, settings, password, last_end):
    end = shift_window(last_end, DIGEST_PERIOD)
    events = events_db.execute("""
        SELECT observed_at, ip, mac FROM events
        WHERE new_unknown = 1 AND observed_at >= ? AND observed_at < ? ORDER BY observed_at, id
        """, (last_end, end)).fetchall()
    if events:
        sessions = presence_sessions(events_db, last_end, end)
        devices = [(f"IP {ip} · MAC {mac}", sessions.get(mac, [(observed_at, observed_at)]))
                   for observed_at, ip, mac in events]
        content = digest_content(last_end, end, devices, unknown_only=True)
        send_message(settings, password, build_message(settings, content, identity=f"unknown-digest:{end}"))
        print(f"SMTP accepted the 12-hour new-address report for {len(devices)} device(s)", flush=True)
    with state:
        state.execute("UPDATE schedule SET last_digest_end = ? WHERE id = 1", (end,))


def deliver_weekly_digest(events_db, state, settings, password, labels, end):
    start = shift_window(end, -WEEKLY_PERIOD)
    rows = presence_sessions(events_db, start, end)
    devices = [(labels.get(mac, f"Без подписи · {mac}"), sessions) for mac, sessions in rows.items()]
    devices.sort(key=lambda device: device[0].casefold())
    content = digest_content(start, end, devices)
    send_message(settings, password, build_message(settings, content, identity=f"weekly-digest:{end}"))
    with state:
        state.execute("UPDATE schedule SET last_weekly_end = ? WHERE id = 1", (end,))
    print(f"SMTP accepted the weekly report for {len(devices)} device(s)", flush=True)


def deliver(events_path, cursor_path, settings, password, labels):
    events_uri = events_path.resolve().as_uri() + "?mode=ro"
    lock_path = cursor_path.with_suffix(".lock")
    with lock_path.open("a") as lock, closing(sqlite3.connect(events_uri, uri=True)) as events_db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(cursor_path)) as cursor_db:
            cursor_db.execute("CREATE TABLE IF NOT EXISTS cursor (id INTEGER PRIMARY KEY CHECK (id = 1), last_event INTEGER NOT NULL)")
            cursor_db.execute("""
                CREATE TABLE IF NOT EXISTS schedule (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_alert_attempt REAL,
                    last_digest_end INTEGER NOT NULL,
                    last_weekly_end INTEGER
                )
                """)
            columns = {row[1] for row in cursor_db.execute("PRAGMA table_info(schedule)")}
            if "last_weekly_end" not in columns:
                with cursor_db:
                    cursor_db.execute("BEGIN IMMEDIATE")
                    if "last_weekday_end" in columns:
                        cursor_db.execute("ALTER TABLE schedule RENAME COLUMN last_weekday_end TO last_weekly_end")
                        cursor_db.execute("UPDATE schedule SET last_weekly_end = NULL")
                    else:
                        cursor_db.execute("ALTER TABLE schedule ADD COLUMN last_weekly_end INTEGER")
            now = time.time()
            boundary = digest_boundary(now)
            weekly_end = weekly_boundary(now)
            saved = cursor_db.execute("SELECT last_event FROM cursor WHERE id = 1").fetchone()
            state = cursor_db.execute("SELECT last_alert_attempt, last_digest_end, last_weekly_end FROM schedule WHERE id = 1").fetchone()
            with cursor_db:
                if saved is None:
                    last_event = events_db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
                    cursor_db.execute("INSERT INTO cursor VALUES (1, ?)", (last_event,))
                    print(f"Alert delivery starts after event {last_event}", flush=True)
                else:
                    last_event = saved[0]
                if state is None:
                    last_sent = events_db.execute("SELECT observed_at FROM events WHERE id = ? AND new_unknown = 1",
                                                  (last_event,)).fetchone() if saved else None
                    state = (last_sent[0] if last_sent else None, boundary, weekly_end)
                    cursor_db.execute("INSERT INTO schedule VALUES (1, ?, ?, ?)", state)
                elif state[2] is None:
                    state = (*state[:2], weekly_end)
                    cursor_db.execute("UPDATE schedule SET last_weekly_end = ? WHERE id = 1", (weekly_end,))

            last_attempt, last_end, last_weekly = state
            deliver_alert(events_db, cursor_db, settings, password, now, last_event, last_attempt)
            if last_end < boundary:
                deliver_unknown_digest(events_db, cursor_db, settings, password, last_end)
            if last_weekly < weekly_end:
                deliver_weekly_digest(events_db, cursor_db, settings, password, labels,
                                      shift_window(last_weekly, WEEKLY_PERIOD))


def example_message(settings, kind):
    now = time.time()
    if kind == "alert":
        content = alert_content([(1, now, "10.42.0.42", "02:00:00:00:00:42")])
    elif kind == "unknown":
        end = digest_boundary(now)
        start = shift_window(end, -DIGEST_PERIOD)
        devices = [("IP 10.42.0.42 · MAC 02:00:00:00:00:42", [(start + 30120, start + 32400)])]
        content = digest_content(start, end, devices, unknown_only=True)
    else:
        end = weekly_boundary(now)
        start = shift_window(end, -WEEKLY_PERIOD)
        devices = [
            ("Laptop", [(start + 480, start + 97680)]),
            ("Tablet", [(start + 5400, start + 61800)]),
        ]
        content = digest_content(start, end, devices)
    return build_message(settings, content, example=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    credential_dir = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/etc/lan-monitor"))
    parser.add_argument("--config", type=Path, default=credential_dir / "mail.toml")
    parser.add_argument("--password-file", type=Path, default=credential_dir / "smtp-password")
    parser.add_argument("--db", type=Path, default=Path("/var/lib/lan-monitor/presence.sqlite3"))
    parser.add_argument("--cursor", type=Path, default=Path("/var/lib/lan-monitor/mail-delivery.sqlite3"))
    parser.add_argument("--labels", type=Path, default=credential_dir / "devices.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="Send one test email without changing delivery history")
    mode.add_argument("--example", choices=("alert", "digest", "unknown"), help="Send one labeled example with sample data")
    args = parser.parse_args()
    os.umask(0o077)

    try:
        settings = load_settings(args.config)
        password = args.password_file.read_text(encoding="utf-8").rstrip("\r\n")
        if not password or "\n" in password or "\r" in password:
            raise ValueError("A single SMTP password is required")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"Unable to load mail settings ({type(error).__name__})\n")

    try:
        if args.test or args.example:
            message = example_message(settings, args.example) if args.example else build_message(settings)
            send_message(settings, password, message)
            print(f"SMTP accepted the test email {message['Message-ID']}")
        else:
            labels, _ = load_devices(args.labels)
            deliver(args.db, args.cursor, settings, password, labels)
    except smtplib.SMTPResponseException as error:
        sys.exit(f"SMTP returned {error.smtp_code} ({type(error).__name__}); pending alerts will be retried")
    except (OSError, sqlite3.Error) as error:
        sys.exit(f"Mail delivery failed ({type(error).__name__}); pending alerts will be retried")


if __name__ == "__main__":
    main()
