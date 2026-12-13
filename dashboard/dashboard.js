"use strict";

const find = id => document.getElementById(id);
const panels = Array.from(document.querySelectorAll("main > section"));
const tabs = Array.from(document.querySelectorAll(".top nav a"));
const connection = find("connection");
const scanStatus = find("scan-status");
const deviceForm = find("device-form");
const settingsForm = find("settings-form");
const message = find("form-message");
const before = new URLSearchParams(location.search).get("before");
let settingsDirty = false;
let admin = false;

function node(tag, className, value) {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = value;
  return element;
}

function timestamp(iso, withDate = false) {
  const clock = iso.slice(11, 16);
  return withDate ? `${iso.slice(0, 10)} ${clock}` : clock;
}

function showPanel() {
  const requested = location.hash === "#mail" ? "settings" : location.hash.slice(1);
  const active = panels.some(panel => panel.id === requested) ? requested : "online";
  for (const panel of panels) panel.hidden = panel.id !== active;
  for (const tab of tabs) {
    if (tab.hash === `#${active}`) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  message.hidden = true;
}

function fillDevice(device) {
  for (const key of ["mac", "name", "ip"]) deviceForm.elements[key].value = device[key] || "";
  deviceForm.elements.name.focus();
}

function button(caption, click) {
  const item = node("button", "compact", caption);
  item.type = "button";
  item.addEventListener("click", click);
  return item;
}

function deviceRow(device, {manageable = false, overview = false} = {}) {
  const row = node("li", "device", "");
  const name = node("span", "name", "");
  if (overview && device.name) {
    row.classList.add("overview-known");
    const active = device.state === "online";
    const light = node("span", active ? "lamp lit" : "lamp", "");
    light.setAttribute("role", "img");
    light.setAttribute("aria-label", active ? "Online" : "No recent response");
    name.append(light);
  }
  if (overview && !device.name) row.classList.add("overview-unknown");
  if (!device.name) name.append(node("span", "mark", "?"));
  name.append(node("strong", "", device.name || "Unlabeled device"));
  row.append(name);
  if (!overview || !device.name) {
    row.append(node("span", "detail", device.ip || "—"), node("span", "detail mac", device.mac));
  }
  if (manageable && admin) {
    const actions = node("span", "actions", "");
    actions.append(button("Edit", () => fillDevice(device)), button("Remove", () => {
      if (window.confirm(`Remove the label “${device.name}”?`)) {
        save("devices", {action: "remove", mac: device.mac}, "Label removed.");
      }
    }));
    row.append(actions);
  } else if (admin && !device.name) {
    row.append(button("Label device", () => {
      location.hash = "devices";
      showPanel();
      fillDevice(device);
    }));
  }
  return row;
}

function journalRow(entry, detection = false) {
  const row = node("li", "event", "");
  const time = node("time", "", timestamp(entry.observed_at, true));
  time.dateTime = entry.observed_at;
  const label = entry.name || entry.mac;
  const action = detection ? (entry.new_unknown ? "first seen" : "returned")
    : (entry.kind === "disappeared" ? "went offline" : "came online");
  const text = node("span", "event-text", "");
  if (detection || !entry.name) text.append(node("span", "mark", "?"));
  text.append(node("span", "", `${label} · ${action}`));
  if (entry.ip) text.append(node("span", "muted", ` · ${entry.ip}`));
  row.append(time, text);
  return row;
}

function renderList(id, entries, row, empty) {
  find(id).replaceChildren(...(entries.length ? entries.map(row) : [node("li", "muted", empty)]));
}

function renderMetrics(id, rows) {
  find(id).replaceChildren(...rows.flatMap(([label, value]) => [node("dt", "muted", label), node("dd", "", value)]));
}

function duration(seconds, seen = false) {
  const minutes = Math.floor(seconds / 60);
  if (!minutes) return seen ? "< 1 min" : "0 min";
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (!hours) return `${rest} min`;
  return rest ? `${hours} h ${rest} min` : `${hours} h`;
}

function renderActivity(activity, timezone) {
  const {boundaries, devices} = activity;
  find("activity-window").textContent = `${timestamp(boundaries[0], true)} — ${timestamp(boundaries.at(-1), true)} · ${timezone}`;
  const ticks = node("div", "activity-ticks", "");
  for (const index of [0, 6, 12, 18, 24]) ticks.append(node("span", "", timestamp(boundaries[index])));
  find("activity-axis").replaceChildren(ticks);
  renderList("activity-list", devices, device => {
    const row = node("li", "activity-row", "");
    const track = node("div", "activity-track", "");
    const name = node("strong", "activity-name", device.name || device.mac);
    if (!device.name) name.prepend(node("span", "mark", "?"));
    for (const [index, seconds] of device.seconds.entries()) {
      const cell = node("span", "activity-hour", "");
      cell.title = `${timestamp(boundaries[index], true)}–${timestamp(boundaries[index + 1])} · ${duration(seconds, device.seen[index])}`;
      if (device.seen[index]) {
        const fill = node("span", "activity-fill", "");
        fill.style.width = `${Math.max(3, seconds / 36)}%`;
        cell.append(fill);
      }
      track.append(cell);
    }
    const total = node("span", "activity-total", duration(device.total, device.seen.includes(true)));
    row.append(name, track, total);
    return row;
  }, "No devices recorded in this period.");
}

function render(data) {
  admin = data.admin;
  const unnamed = data.devices.filter(device => !device.name);
  connection.hidden = data.scan_fresh;
  connection.textContent = data.last_scan ? "Scan data is stale." : "Waiting for the first scan.";

  renderList("device-list", [...unnamed, ...data.overview], device => deviceRow(device, {overview: true}), "No devices to display.");
  renderList("detection-list", data.detections, entry => journalRow(entry, true), "No alerts yet.");
  renderList("event-list", data.journal, entry => journalRow(entry), "No log entries yet.");
  if (!find("known-list").contains(document.activeElement)) {
    renderList("known-list", data.known, device => deviceRow(device, {manageable: true}), "No labeled devices yet.");
  }

  find("recent").hidden = before === null;
  const older = find("older");
  older.hidden = data.older_before === null;
  if (!older.hidden) older.href = `/lan?before=${data.older_before}#journal`;

  for (const hint of document.querySelectorAll(".admin-access")) hint.hidden = admin;
  deviceForm.hidden = settingsForm.hidden = !admin;
  renderMetrics("current-settings", [["Scan interval", `${data.settings.interval} s`],
    ["Absence before repeat alert", `${data.settings.unknown_silence} s`]]);
  if (!settingsDirty) {
    settingsForm.elements.interval.value = data.settings.interval;
    settingsForm.elements.unknown_silence.value = data.settings.unknown_silence;
  }

  if (data.activity) renderActivity(data.activity, data.timezone);

  const mail = [["Email delivery", data.mail.configured ? "Configured" : "Status unavailable"],
    ["Urgent alerts", "On detection"],
    ["New MAC digest", `Checks at 09:00 and 21:00 (${data.timezone}). Email is sent if an unlabeled MAC was seen for the first time.`],
    ["Weekly summary", `Sunday at 12:00 (${data.timezone})`]];
  if (data.mail.recipient) mail.unshift(["Recipient", data.mail.recipient]);
  if (data.mail.last_digest_check) mail.push(["Last new MAC check", timestamp(data.mail.last_digest_check, true)]);
  renderMetrics("mail-list", mail);
}

async function update() {
  try {
    const query = new URLSearchParams();
    if (before !== null) query.set("before", before);
    if (location.hash === "#activity") query.set("activity", "1");
    const response = await fetch(`/lan/api${query.size ? `?${query}` : ""}`, {cache: "no-store"});
    if (!response.ok) throw new Error("Dashboard data unavailable");
    render(await response.json());
  } catch {
    connection.textContent = "Connection to the monitor lost.";
    connection.hidden = false;
  }
}

async function poll() {
  await update();
  window.setTimeout(poll, 5000);
}

async function pollScan() {
  let scanning = false;
  try {
    const response = await fetch("/lan/api/scan", {cache: "no-store"});
    if (response.ok) scanning = (await response.json()).scanning === true;
  } catch {
    scanning = false;
  }
  scanStatus.classList.toggle("active", scanning);
  window.setTimeout(pollScan, 1000);
}

async function save(endpoint, data, success, afterSave) {
  if (!admin) return;
  message.hidden = false;
  message.textContent = "Saving…";
  try {
    const response = await fetch(`/lan/api/${endpoint}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(data),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    if (afterSave) afterSave();
    if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
    await update();
    message.textContent = success;
  } catch (error) {
    message.textContent = error.message || "Could not save your changes.";
  }
}

settingsForm.addEventListener("input", () => { settingsDirty = true; });
settingsForm.addEventListener("submit", event => {
  event.preventDefault();
  save("settings", {interval: settingsForm.elements.interval.valueAsNumber,
    unknown_silence: settingsForm.elements.unknown_silence.valueAsNumber},
  "Settings saved. They will take effect on the next scan.", () => { settingsDirty = false; });
});
deviceForm.addEventListener("submit", event => {
  event.preventDefault();
  save("devices", {action: "save", ...Object.fromEntries(new FormData(deviceForm))},
    "Device label saved.", () => deviceForm.reset());
});
window.addEventListener("hashchange", () => {
  showPanel();
  if (location.hash === "#activity") update();
});
showPanel();
poll();
pollScan();
