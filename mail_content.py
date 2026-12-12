"""Text and HTML versions of the home network emails."""

from dataclasses import dataclass
from datetime import datetime
from html import escape

from monitor import TIME_ZONE


@dataclass(frozen=True)
class Content:
    subject: str
    intro: str
    sections: list[tuple[str, list[str]]]


def interval_label(start, end):
    first = datetime.fromtimestamp(start, TIME_ZONE)
    last = datetime.fromtimestamp(end, TIME_ZONE)
    finish = last.strftime("%H:%M" if first.date() == last.date() else "%d.%m %H:%M")
    return f"{first:%d.%m %H:%M}–{finish}"


def duration(seconds):
    minutes = int(seconds // 60)
    if not minutes:
        return "меньше минуты"
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes} мин"
    return f"{hours} ч {minutes:02} мин" if minutes else f"{hours} ч"


def alert_content(events):
    title = "Новое устройство в локальной сети" if len(events) == 1 else "Новые устройства в локальной сети"
    sections = []
    for _, observed_at, ip, mac in events:
        local_time = datetime.fromtimestamp(observed_at, TIME_ZONE)
        sections.append((f"🕒 {local_time:%d.%m %H:%M %Z} · IP {ip} · MAC {mac}", []))
    return Content(f"🚨 {title}", "", sections)


def session_label(start, end):
    first = datetime.fromtimestamp(start, TIME_ZONE).strftime("%H:%M")
    last = datetime.fromtimestamp(end, TIME_ZONE).strftime("%H:%M")
    return first if first == last else f"{first}–{last}"


def digest_content(start, end, devices, *, unknown_only=False):
    period = interval_label(start, end)
    sections = [] if devices else [("За этот период записей нет.", [])]
    for name, sessions in devices:
        total = sum(last - first for first, last in sessions)
        label = f"{name} — {duration(total)}"
        if unknown_only:
            times = ", ".join(session_label(first, last) for first, last in sessions)
            sections.append((f"❓ {label}", [times]))
        else:
            sections.append((label, []))
    subject = "🛡️ Новые MAC за 12 часов" if unknown_only else "📊 Кто был в сети за неделю"
    return Content(subject, f"🕒 {period} · {TIME_ZONE.key}", sections)


def render(content, example=False):
    example_note = "Пример оформления. Данные условные."
    lines = [content.intro] if content.intro else []
    if example:
        lines.insert(0, example_note)
    for label, details in content.sections:
        if lines:
            lines.append("")
        lines.extend([label, *details])

    sections = []
    for label, details in content.sections:
        detail_lines = "<br>" + "<br>".join(escape(detail) for detail in details) if details else ""
        sections.append(f"""
            <tr><td style="padding:13px 0;border-top:1px solid #dce5ef;line-height:1.55">
              <strong>{escape(label)}</strong><span style="color:#435468">{detail_lines}</span>
            </td></tr>""")
    banner = f'<p style="color:#795411">{example_note}</p>' if example else ""
    intro = f'<p style="line-height:1.5">{escape(content.intro)}</p>' if content.intro else ""
    html = f"""<!doctype html>
<html lang="ru"><body style="margin:0;background:#f2f5f9;color:#162638;font:15px Arial,sans-serif">
  <table role="presentation" align="center" width="100%" style="max-width:620px;background:#ffffff">
    <tr><td style="padding:22px 24px;background:#193755;color:#ffffff">
      <div style="font-size:13px;color:#dce9f7">Монитор локальной сети</div>
    </td></tr>
    <tr><td style="padding:12px 24px 20px">
      {banner}{intro}
      <table role="presentation" width="100%">{''.join(sections)}</table>
    </td></tr>
  </table>
</body></html>"""
    return "\n".join(lines) + "\n", html
