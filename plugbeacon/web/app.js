"use strict";

/* ---------------------------------------------------------------- state */
const state = {
  data: null,
  tab: "devices",
  holdUntil: 0,
  openBulbs: new Set(),
  editing: null,
  loading: false,
};

const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const ACTIONS = {
  plug: [["on", "On"], ["off", "Off"]],
  // Bulb brightness, colour temperature, and colour live in the “Also set”
  // checkboxes, so the main action stays a simple On/Off choice.
  mesh: [["on", "On"], ["off", "Off"]],
};
const ACTION_DEFAULTS = { level: 50, temperature: 2700, colour: "#ffcc88" };

const ESCAPES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ESCAPES[c]);
const $ = (selector) => document.querySelector(selector);
const normalizeMac = (value) => String(value ?? "").replace(/[^0-9a-fA-F]/g, "").toLowerCase();

/* ------------------------------------------------------------------ api */
async function api(path, options = {}) {
  const headers = Object.assign(
    { Accept: "application/json", "X-Requested-With": "PlugBeacon" },
    options.headers || {},
  );
  let body = options.body;
  if (body !== undefined && typeof body !== "string") {
    body = JSON.stringify(body);
    headers["Content-Type"] = "application/json";
  }
  const response = await fetch(path, {
    method: options.method || "GET",
    headers,
    body,
    credentials: "same-origin",
  });
  if (response.status === 401) {
    window.location.href = "/";
    throw new Error("Signed out");
  }
  let data = {};
  try {
    data = await response.json();
  } catch (error) {
    data = {};
  }
  if (!response.ok) {
    throw new Error(data.error || `Request failed (${response.status})`);
  }
  return data;
}

let toastTimer = null;
function toast(message, bad = false) {
  const element = $("#toast");
  element.textContent = message;
  element.classList.toggle("bad", bad);
  element.hidden = false;
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { element.hidden = true; }, 3600);
}

function fail(error) {
  toast(error && error.message ? error.message : String(error), true);
}

/* -------------------------------------------------------------- helpers */
function whenText(epoch) {
  if (!epoch) return "";
  const date = new Date(Number(epoch) * 1000);
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function nextText(iso) {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  const today = new Date();
  const sameDay = date.toDateString() === today.toDateString();
  return sameDay
    ? date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : date.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
}

function dueText(seconds) {
  const value = Math.max(0, Math.round(Number(seconds) || 0));
  if (value < 90) return `in ${value} s`;
  return `in ${Math.round(value / 60)} min`;
}

function hslToHex(hue, saturation, lightness) {
  const h = ((Number(hue) % 360) + 360) % 360 / 360;
  const s = Math.max(0, Math.min(100, Number(saturation))) / 100;
  const l = Math.max(0, Math.min(100, Number(lightness))) / 100;
  if (s === 0) {
    const grey = Math.round(l * 255);
    return `#${[grey, grey, grey].map((v) => v.toString(16).padStart(2, "0")).join("")}`;
  }
  const q = l < 0.5 ? l * (1 + s) : l + s - l * s;
  const p = 2 * l - q;
  const channel = (t) => {
    let v = t;
    if (v < 0) v += 1;
    if (v > 1) v -= 1;
    if (v < 1 / 6) return p + (q - p) * 6 * v;
    if (v < 1 / 2) return q;
    if (v < 2 / 3) return p + (q - p) * (2 / 3 - v) * 6;
    return p;
  };
  const rgb = [channel(h + 1 / 3), channel(h), channel(h - 1 / 3)];
  return `#${rgb.map((v) => Math.round(v * 255).toString(16).padStart(2, "0")).join("")}`;
}

function bulbColour(bulb) {
  if (bulb.mode === "colour" && bulb.hue !== null && bulb.hue !== undefined) {
    return hslToHex(bulb.hue, bulb.saturation ?? 100, 55);
  }
  return ACTION_DEFAULTS.colour;
}

function bulbSummary(bulb) {
  const bits = [];
  if (bulb.on === true) bits.push("On");
  else if (bulb.on === false) bits.push("Off");
  else bits.push("State unknown");
  if (bulb.level_pct !== null && bulb.level_pct !== undefined) {
    bits.push(`${Math.round(bulb.level_pct)}%`);
  }
  if (bulb.mode === "colour") bits.push("colour mode");
  else if (bulb.temperature) bits.push(`${Math.round(bulb.temperature)} K`);
  return bits.join(" · ");
}

/* ------------------------------------------------------------- rendering */
const rendered = {};

function setHTML(id, html) {
  if (rendered[id] === html) return;
  const element = document.getElementById(id);
  if (!element) return;
  rendered[id] = html;
  element.innerHTML = html;
}

function invalidate(id) {
  delete rendered[id];
}

function renderService(data) {
  const service = data.service || {};
  const dot = $("#radio-dot");
  const healthy = service.radio_ok !== false && service.can_send !== false;
  dot.className = "dot " + (healthy ? "ok" : "bad");
  const notes = [];
  if (data.auth === false) {
    notes.push("No password: anyone on this network can control these devices.");
  }
  if (service.can_send === false) {
    notes.push(`The ${service.radio || "selected"} radio cannot send commands.`);
  }
  if (service.radio_ok === false && service.radio_message) {
    notes.push(service.radio_message);
  }
  if (data.bulb_error) notes.push(`Mesh unavailable: ${data.bulb_error}`);
  const mesh = service.mesh || {};
  if (mesh.error && !data.bulb_error) notes.push(`Mesh: ${mesh.error}`);
  const note = $("#service-note");
  note.textContent = notes.join(" ");
  note.hidden = notes.length === 0;
  note.classList.toggle("bad", service.can_send === false);
  $("#bulb-count").textContent = data.bulbs.length
    ? `${data.bulbs.length} saved`
    : "";
}

function renderPlugs(plugs) {
  $("#plugs-empty").hidden = plugs.length !== 0;
  const html = plugs.map((plug) => {
    const last = plug.last
      ? `${plug.last.value ? "Last: on" : "Last: off"} · ${whenText(plug.last.time)}`
      : "No command yet";
    return `<article class="card" data-kind="plug" data-mac="${esc(plug.mac)}">
      <div class="card-head">
        <div>
          <h3>${esc(plug.name)}</h3>
          <p class="muted">${esc(plug.mac)} · ${last}</p>
        </div>
        ${plug.on === null ? "" : `<span class="pill ${plug.on ? "on" : "off"}">${plug.on ? "On" : "Off"}</span>`}
      </div>
      <div class="actions">
        <button type="button" data-act="plug" data-value="1">On</button>
        <button type="button" data-act="plug" data-value="0">Off</button>
      </div>
    </article>`;
  }).join("");
  setHTML("plugs", html);
}

function renderBulbs(bulbs) {
  $("#bulbs-empty").hidden = bulbs.length !== 0;
  const html = bulbs.map((bulb) => {
    const open = state.openBulbs.has(bulb.id) ? " open" : "";
    const level = Math.round(bulb.level_pct ?? 100);
    const span = Array.isArray(bulb.temperature_range) ? bulb.temperature_range : [];
    const spanOk = span.length === 2
      && Number(span[0]) >= 1000 && Number(span[1]) <= 10000
      && Number(span[0]) < Number(span[1]);
    const tmin = spanOk ? Math.round(Number(span[0])) : 2000;
    const tmax = spanOk ? Math.round(Number(span[1])) : 6500;
    const temp = Math.min(tmax, Math.max(tmin, Math.round(bulb.temperature ?? 2700)));
    const colour = bulbColour(bulb);
    const colourUI = bulb.has_colour
      ? `<div class="control">
          <label>Colour</label>
          <div class="colour-row">
            <input type="color" data-colour value="${colour}" aria-label="Colour for ${esc(bulb.name)}">
            <button type="button" data-act="colour">Set colour</button>
          </div>
        </div>`
      : "";
    const tempUI = bulb.has_temperature
      ? `<div class="control">
          <label>Colour temperature <output>${temp} K</output></label>
          <input type="range" data-temp min="${tmin}" max="${tmax}" step="50" value="${temp}" aria-label="Colour temperature for ${esc(bulb.name)}">
        </div>`
      : "";
    return `<article class="card" data-kind="bulb" data-u="${bulb.unicast}">
      <div class="card-head">
        <div>
          <h3>${esc(bulb.name)}</h3>
          <p class="muted">${esc(bulb.address)} · ${bulbSummary(bulb)}</p>
        </div>
        ${bulb.on === null || bulb.on === undefined ? "" : `<span class="pill ${bulb.on ? "on" : "off"}">${bulb.on ? "On" : "Off"}</span>`}
      </div>
      <div class="actions">
        <button type="button" data-act="power" data-value="1">On</button>
        <button type="button" data-act="power" data-value="0">Off</button>
        <button type="button" class="ghost" data-act="status">Read status</button>
      </div>
      <details class="controls" data-u="${bulb.unicast}"${open}>
        <summary>Brightness &amp; colour</summary>
        <div class="control">
          <label>Brightness <output>${level}%</output></label>
          <input type="range" data-level min="0" max="100" step="1" value="${level}" aria-label="Brightness for ${esc(bulb.name)}">
          <p class="muted">0 turns the bulb off.</p>
        </div>
        ${tempUI}
        ${colourUI}
      </details>
    </article>`;
  }).join("");
  setHTML("bulbs", html);
}

function renderSchedules(schedules) {
  $("#schedules-empty").hidden = schedules.length !== 0;
  const html = schedules.map((schedule) => {
    const next = schedule.next ? `next ${nextText(schedule.next)}` : "not scheduled";
    const badge = schedule.kind === "mesh" ? "Bulb" : "Plug";
    return `<article class="card" data-schedule="${esc(schedule.id)}">
      <div class="card-head">
        <div>
          <h3>${esc(schedule.name)}</h3>
          <p class="muted">${badge} · ${esc(schedule.days_text)} · ${esc(schedule.time)} · ${esc(schedule.action_text)}</p>
          <p class="muted">${esc(schedule.targets_text)} · ${next}</p>
        </div>
        <label class="switch" title="Enable or disable">
          <input type="checkbox" data-sched-toggle ${schedule.enabled ? "checked" : ""} aria-label="Enable ${esc(schedule.name)}">
          <span></span>
        </label>
      </div>
      <div class="actions">
        <button type="button" class="ghost small" data-sched-edit>Edit</button>
        <button type="button" class="danger ghost small" data-sched-delete>Delete</button>
      </div>
    </article>`;
  }).join("");
  setHTML("schedules", html);
}

function renderRetries(retries) {
  const items = retries.items || [];
  $("#retries-summary").textContent = items.length
    ? `${items.length} pending. A failed scheduled action retries once a minute.`
    : "Nothing is waiting to retry.";
  $("#cancel-retries").disabled = items.length === 0;
  const html = items.map((item) => {
    const target = item.target ? ` · ${esc(item.target)}` : "";
    return `<article class="card" data-kind="${esc(item.kind)}">
      <div class="card-head">
        <div>
          <h3>${esc(item.name || item.target || "Unknown device")}</h3>
          <p class="muted">${esc(item.kind === "mesh" ? "Bulb" : "Plug")}${target} · ${esc(item.action_text)} · ${dueText(item.due_in)}</p>
          <p class="muted">${esc(item.source)} · ${item.attempts} attempt${item.attempts === 1 ? "" : "s"}</p>
          ${item.error ? `<p class="error">${esc(item.error)}</p>` : ""}
        </div>
        <button type="button" class="danger ghost small" data-retry-cancel data-kind="${esc(item.kind)}" data-target="${esc(item.target)}">Cancel</button>
      </div>
    </article>`;
  }).join("");
  setHTML("retries", html);
}

function render() {
  if (!state.data) return;
  const data = state.data;
  const logout = $("#logout");
  if (logout) logout.hidden = !data.auth;
  renderService(data);
  if (Date.now() >= state.holdUntil) {
    renderPlugs(data.plugs || []);
    renderBulbs(data.bulbs || []);
  }
  renderSchedules(data.schedules || []);
  renderRetries(data.retries || {});
  const count = (data.retries || {}).count || 0;
  const badge = $("#retry-badge");
  badge.textContent = String(count);
  badge.hidden = count === 0;
}

/* ------------------------------------------------------------ refreshing */
async function refresh() {
  if (state.loading || document.hidden) return;
  state.loading = true;
  try {
    state.data = await api("/api/state");
    render();
  } catch (error) {
    fail(error);
  } finally {
    state.loading = false;
  }
}

function setTab(name) {
  if (!["devices", "schedules", "retries"].includes(name)) name = "devices";
  state.tab = name;
  document.querySelectorAll(".tab").forEach((tab) => {
    const active = tab.dataset.tab === name;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll(".panel").forEach((panel) => {
    panel.classList.toggle("is-active", panel.id === `panel-${name}`);
  });
  if (window.location.hash !== `#${name}`) {
    window.history.replaceState(null, "", `#${name}`);
  }
  if (name === "retries") refresh();
}

/* ------------------------------------------------------------ device ops */
function cardBusy(card, busy) {
  if (!card) return;
  card.setAttribute("aria-busy", busy ? "true" : "false");
  card.querySelectorAll("button").forEach((button) => {
    button.disabled = busy;
  });
  const button = card.querySelector(`button[data-act="plug"], button[data-act="power"]`);
  if (button) button.classList.toggle("busy", busy);
}

async function switchPlugs(macs, value, card) {
  cardBusy(card, true);
  try {
    const reply = await api("/api/plugs/switch", {
      method: "POST",
      body: macs ? { macs, value } : { all: true, value },
    });
    toast(value ? "Sent ON" : "Sent OFF");
    if (reply.result && reply.result.names) {
      // The state poll refreshes the cards and last-command times.
    }
    await refresh();
  } catch (error) {
    fail(error);
  } finally {
    cardBusy(card, false);
  }
}

async function bulbAction(card, unicast, action, value) {
  cardBusy(card, true);
  try {
    const reply = await api("/api/bulbs/control", {
      method: "POST",
      body: { unicast, action, value },
    });
    applyBulbStatus(unicast, reply.status);
    toast("Bulb updated");
    await refresh();
  } catch (error) {
    fail(error);
    // The slider already moved; put it back to the last known state.
    state.holdUntil = 0;
    invalidate("bulbs");
    if (state.data) render();
  } finally {
    cardBusy(card, false);
  }
}

async function bulbStatus(card, unicast) {
  cardBusy(card, true);
  try {
    const reply = await api(`/api/bulbs/${unicast}/status`);
    applyBulbStatus(unicast, reply.status);
    toast("Status read");
    await refresh();
  } catch (error) {
    fail(error);
  } finally {
    cardBusy(card, false);
  }
}

function applyBulbStatus(unicast, status) {
  if (!state.data || !status) return;
  const bulb = (state.data.bulbs || []).find((item) => item.unicast === Number(unicast));
  if (!bulb) return;
  ["on", "level_pct", "temperature", "hue", "saturation", "mode"].forEach((key) => {
    if (status[key] !== undefined) bulb[key] = status[key];
  });
  render();
}

/* --------------------------------------------------------------- events */
document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => setTab(tab.dataset.tab));
});

$("#logout").addEventListener("click", async () => {
  try {
    await api("/api/logout", { method: "POST", body: {} });
  } catch (error) {
    /* the reload below shows the login page anyway */
  }
  window.location.href = "/";
});

$("#plugs").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-act='plug']");
  if (!button) return;
  const card = button.closest("article[data-mac]");
  switchPlugs([card.dataset.mac], Number(button.dataset.value), card);
});

document.querySelectorAll("[data-bulk-plugs]").forEach((button) => {
  button.addEventListener("click", () => {
    switchPlugs(null, Number(button.dataset.bulkPlugs), null);
  });
});

$("#bulbs").addEventListener("click", (event) => {
  const button = event.target.closest("button[data-act]");
  if (!button) return;
  const card = button.closest("article[data-u]");
  if (!card) return;
  const unicast = Number(card.dataset.u);
  const action = button.dataset.act;
  if (action === "power") bulbAction(card, unicast, "power", button.dataset.value === "1");
  else if (action === "status") bulbStatus(card, unicast);
  else if (action === "colour") {
    const input = card.querySelector("[data-colour]");
    bulbAction(card, unicast, "colour", input ? input.value : ACTION_DEFAULTS.colour);
  }
});

$("#bulbs").addEventListener("input", (event) => {
  const input = event.target;
  if (!input.matches("input[type='range']")) return;
  state.holdUntil = Date.now() + 5000;
  const output = input.closest(".control")?.querySelector("output");
  if (!output) return;
  output.textContent = input.matches("[data-level]")
    ? `${input.value}%`
    : `${input.value} K`;
});

$("#bulbs").addEventListener("change", (event) => {
  const input = event.target;
  if (!input.matches("input[type='range']")) return;
  const card = input.closest("article[data-u]");
  const unicast = Number(card.dataset.u);
  if (input.matches("[data-level]")) {
    bulbAction(card, unicast, "level", Number(input.value));
  } else if (input.matches("[data-temp]")) {
    bulbAction(card, unicast, "temperature", Number(input.value));
  }
});

document.addEventListener("toggle", (event) => {
  const details = event.target.closest?.("details[data-u]");
  if (!details) return;
  const key = `bulb:0x${String(details.dataset.u).padStart(4, "0")}`;
  if (details.open) state.openBulbs.add(key);
  else state.openBulbs.delete(key);
}, true);

document.addEventListener("pointerdown", (event) => {
  if (event.target.closest(".controls, .sheet")) {
    state.holdUntil = Date.now() + 2500;
  }
}, true);

$("#schedules").addEventListener("change", async (event) => {
  const toggle = event.target.closest("[data-sched-toggle]");
  if (!toggle) return;
  const card = toggle.closest("article[data-schedule]");
  const id = card.dataset.schedule;
  try {
    const reply = await api(`/api/schedules/${encodeURIComponent(id)}/enabled`, {
      method: "POST",
      body: { enabled: toggle.checked },
    });
    state.data.schedules = reply.schedules;
    renderSchedules(reply.schedules);
  } catch (error) {
    toggle.checked = !toggle.checked;
    fail(error);
  }
});

$("#schedules").addEventListener("click", async (event) => {
  const card = event.target.closest("article[data-schedule]");
  if (!card) return;
  const id = card.dataset.schedule;
  const schedule = (state.data.schedules || []).find((item) => item.id === id);
  if (event.target.closest("[data-sched-edit]")) {
    if (schedule) openSchedule(schedule);
    return;
  }
  if (event.target.closest("[data-sched-delete]")) {
    if (!window.confirm(`Delete schedule “${schedule ? schedule.name : id}”?`)) return;
    try {
      const reply = await api(`/api/schedules/${encodeURIComponent(id)}`, { method: "DELETE" });
      state.data.schedules = reply.schedules;
      renderSchedules(reply.schedules);
      toast("Schedule deleted");
    } catch (error) {
      fail(error);
    }
  }
});

$("#retries").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-retry-cancel]");
  if (!button) return;
  button.disabled = true;
  try {
    const reply = await api("/api/retries/cancel", {
      method: "POST",
      body: { kind: button.dataset.kind, target: button.dataset.target },
    });
    state.data.retries = { count: reply.count || 0, items: reply.items || [] };
    renderRetries(state.data.retries);
    render();
    toast("Retry cancelled");
  } catch (error) {
    button.disabled = false;
    fail(error);
  }
});

$("#cancel-retries").addEventListener("click", async () => {
  if (!window.confirm("Cancel every pending retry?")) return;
  try {
    const reply = await api("/api/retries/cancel", { method: "POST", body: {} });
    state.data.retries = { count: reply.count || 0, items: reply.items || [] };
    render();
    toast("Retry queue cleared");
  } catch (error) {
    fail(error);
  }
});

/* ------------------------------------------------------- schedule dialog */
const dialog = $("#schedule-dialog");
const form = $("#schedule-form");
const dayBox = $("#sched-days");
const targetBox = $("#sched-targets");
const allBox = $("#sched-all");

function buildDays() {
  dayBox.innerHTML = DAY_NAMES.map((name, index) =>
    `<button type="button" class="day ghost" data-day="${index}" aria-pressed="false">${name}</button>`
  ).join("");
}

function selectedDays() {
  return [...dayBox.querySelectorAll(".day.is-on")].map((button) => Number(button.dataset.day)).sort();
}

function setDays(days) {
  const wanted = new Set((days || []).map(Number));
  dayBox.querySelectorAll(".day").forEach((button) => {
    const on = wanted.has(Number(button.dataset.day));
    button.classList.toggle("is-on", on);
    button.setAttribute("aria-pressed", on ? "true" : "false");
  });
}

function renderActionOptions(kind, selected) {
  const select = $("#sched-action");
  select.innerHTML = (ACTIONS[kind] || ACTIONS.plug).map(([value, label]) =>
    `<option value="${value}">${label}</option>`
  ).join("");
  if (selected) select.value = selected;
  if (!select.value) select.value = (ACTIONS[kind] || ACTIONS.plug)[0][0];
  const hint = $("#sched-action-hint");
  if (hint) {
    hint.textContent = kind === "mesh"
      ? "Choose On or Off; “Also set” changes brightness, colour, or colour temperature without changing power."
      : "Switch Device type to Bulbs to schedule a bulb.";
  }
  syncExtras();
}

function resetExtras() {
  const level = $("#sched-extra-level");
  const temp = $("#sched-extra-temp");
  const colour = $("#sched-extra-colour");
  if (!level || !temp || !colour) return;
  level.checked = false;
  temp.checked = false;
  colour.checked = false;
  $("#sched-extra-level-value").value = ACTION_DEFAULTS.level;
  $("#sched-extra-temp-value").value = ACTION_DEFAULTS.temperature;
  $("#sched-extra-temp-out").textContent = `${ACTION_DEFAULTS.temperature} K`;
  $("#sched-extra-colour-value").value = ACTION_DEFAULTS.colour;
  $("#sched-extra-colour-hex").textContent = ACTION_DEFAULTS.colour;
  syncExtras();
}

function syncExtras() {
  const box = $("#sched-extras");
  if (!box) return;
  const kind = $("#sched-kind").value;
  const primary = $("#sched-action").value;
  box.hidden = kind !== "mesh";
  if (kind !== "mesh") return;
  const rows = [
    ["level", "#sched-extra-level", "#sched-extra-level-value"],
    ["temperature", "#sched-extra-temp", "#sched-extra-temp-value"],
    ["colour", "#sched-extra-colour", "#sched-extra-colour-value"],
  ];
  const note = $("#sched-extras-note");
  if (note) {
    note.textContent = "The main Action runs first, then each checked extra.";
  }
  rows.forEach(([action, checkSelector, valueSelector]) => {
    const check = $(checkSelector);
    const value = $(valueSelector);
    const disabled = action === primary;
    check.disabled = disabled;
    value.disabled = disabled || !check.checked;
    const row = check.closest(".extra-row");
    if (row) row.classList.toggle("is-off", disabled || !check.checked);
  });
}

function setExtra(action, value) {
  if (value === null || value === undefined || value === "") return;
  const map = {
    level: ["#sched-extra-level", "#sched-extra-level-value"],
    temperature: ["#sched-extra-temp", "#sched-extra-temp-value"],
    colour: ["#sched-extra-colour", "#sched-extra-colour-value"],
  };
  const pair = map[action];
  if (!pair) return;
  $(pair[0]).checked = true;
  $(pair[1]).value = value;
  if (action === "temperature") {
    $("#sched-extra-temp-out").textContent = `${value} K`;
  } else if (action === "colour") {
    $("#sched-extra-colour-hex").textContent = String(value).toLowerCase();
  }
}

function renderTargetOptions(kind, selected) {
  const data = state.data || { plugs: [], bulbs: [] };
  const items = kind === "mesh"
    ? data.bulbs.map((bulb) => ({ value: bulb.address, label: bulb.name, sub: bulb.address }))
    : data.plugs.map((plug) => ({ value: plug.mac, label: plug.name, sub: plug.mac }));
  const wanted = new Set((selected || []).filter((value) => value !== "*"));
  const isWanted = (value) => kind === "plug"
    ? [...wanted].some((item) => normalizeMac(item) === normalizeMac(value))
    : wanted.has(value);
  const all = !selected || selected.includes("*") || selected.length === 0;
  allBox.checked = all;
  allBox.disabled = items.length === 0;
  targetBox.innerHTML = items.map((item) =>
    `<label><input type="checkbox" data-target value="${esc(item.value)}" ${isWanted(item.value) ? "checked" : ""} ${all ? "disabled" : ""}> ${esc(item.label)}<span class="muted">${esc(item.sub)}</span></label>`
  ).join("") || `<p class="muted">No ${kind === "mesh" ? "bulbs" : "plugs"} saved yet.</p>`;
  syncTargets();
}

function syncTargets() {
  const all = allBox.checked;
  targetBox.querySelectorAll("input[data-target]").forEach((input) => {
    input.disabled = all;
    if (all) input.checked = false;
  });
}

function openSchedule(schedule) {
  state.editing = schedule || null;
  form.reset();
  $("#sched-error").hidden = true;
  $("#sched-title").textContent = schedule ? "Edit schedule" : "New schedule";
  $("#sched-id").value = schedule ? schedule.id : "";
  $("#sched-name").value = schedule ? schedule.name : "";
  $("#sched-time").value = schedule ? schedule.time : defaultTime();
  $("#sched-grace").value = schedule ? schedule.grace_minutes : 30;
  $("#sched-repeats").value = schedule ? schedule.repeats : 6;
  $("#sched-hold").value = schedule ? schedule.hold : 0.4;
  const kind = schedule ? schedule.kind : "plug";
  $("#sched-kind").value = kind;
  buildDays();
  setDays(schedule ? schedule.days : [0, 1, 2, 3, 4, 5, 6]);
  renderActionOptions(kind, schedule ? schedule.action : null);
  resetExtras();
  if (schedule && kind === "mesh") {
    const steps = Array.isArray(schedule.steps) ? schedule.steps : [];
    // Older schedules may use brightness/colour as the main action. Move it
    // into an “Also set” checkbox so the simplified editor keeps its value.
    if (["level", "temperature", "colour"].includes(schedule.action)) {
      setExtra(schedule.action, schedule.value);
    }
    steps.slice(1).forEach((step) => setExtra(step.action, step.value));
  }
  syncExtras();
  renderTargetOptions(kind, schedule ? schedule.targets : ["*"]);
  if (!$("#sched-name").value) $("#sched-name").value = "";
  dialog.showModal();
}

function defaultTime() {
  const date = new Date(Date.now() + 60 * 60 * 1000);
  date.setMinutes(0, 0, 0);
  return `${String(date.getHours()).padStart(2, "0")}:00`;
}

$("#new-schedule").addEventListener("click", () => openSchedule(null));
$("#sched-close").addEventListener("click", () => dialog.close());
$("#sched-cancel").addEventListener("click", () => dialog.close());

$("#sched-kind").addEventListener("change", () => {
  const kind = $("#sched-kind").value;
  renderActionOptions(kind, null);
  renderTargetOptions(kind, ["*"]);
});

$("#sched-action").addEventListener("change", () => {
  syncExtras();
});

["#sched-extra-level", "#sched-extra-temp", "#sched-extra-colour"].forEach(
  (selector) => $(selector).addEventListener("change", syncExtras),
);
$("#sched-extra-temp-value").addEventListener("input", () => {
  $("#sched-extra-temp-out").textContent = `${$("#sched-extra-temp-value").value} K`;
});
$("#sched-extra-colour-value").addEventListener("input", () => {
  $("#sched-extra-colour-hex").textContent = $("#sched-extra-colour-value").value;
});

dayBox.addEventListener("click", (event) => {
  const button = event.target.closest("[data-day]");
  if (!button) return;
  const on = !button.classList.contains("is-on");
  button.classList.toggle("is-on", on);
  button.setAttribute("aria-pressed", on ? "true" : "false");
});

document.querySelectorAll("[data-days]").forEach((button) => {
  button.addEventListener("click", () => {
    const preset = button.dataset.days;
    setDays(
      preset === "daily" ? [0, 1, 2, 3, 4, 5, 6]
        : preset === "weekdays" ? [0, 1, 2, 3, 4]
          : [5, 6],
    );
  });
});

allBox.addEventListener("change", syncTargets);

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const errorBox = $("#sched-error");
  errorBox.hidden = true;
  const kind = $("#sched-kind").value;
  const action = $("#sched-action").value;
  const days = selectedDays();
  const all = allBox.checked;
  const targets = all ? ["*"] : [...targetBox.querySelectorAll("input[data-target]:checked")].map((input) => input.value);
  const name = $("#sched-name").value.trim();
  const steps = [];
  if (kind === "mesh") {
    steps.push({ action, value: null });
    if (action !== "level" && $("#sched-extra-level").checked) {
      steps.push({ action: "level", value: $("#sched-extra-level-value").value });
    }
    if (action !== "temperature" && $("#sched-extra-temp").checked) {
      steps.push({ action: "temperature", value: $("#sched-extra-temp-value").value });
    }
    if (action !== "colour" && $("#sched-extra-colour").checked) {
      steps.push({ action: "colour", value: $("#sched-extra-colour-value").value });
    }
  }
  const payload = {
    name,
    kind,
    action,
    time: $("#sched-time").value,
    days,
    targets,
    repeats: Number($("#sched-repeats").value),
    hold: Number($("#sched-hold").value),
    grace_minutes: Number($("#sched-grace").value),
    enabled: state.editing ? state.editing.enabled : true,
    value: null,
    steps: steps.length > 1 ? steps : null,
  };
  if (state.editing) payload.id = state.editing.id;

  const problem = !name ? "Give the schedule a name."
    : !payload.time ? "Choose a time."
      : days.length === 0 ? "Choose at least one day."
        : targets.length === 0 ? "Choose at least one target."
          : "";
  if (problem) {
    errorBox.textContent = problem;
    errorBox.hidden = false;
    return;
  }
  const button = $("#sched-save");
  button.disabled = true;
  button.classList.add("busy");
  try {
    const reply = await api("/api/schedules", { method: "POST", body: payload });
    state.data.schedules = reply.schedules;
    renderSchedules(reply.schedules);
    dialog.close();
    toast(state.editing ? "Schedule updated" : "Schedule created");
    refresh();
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
  } finally {
    button.disabled = false;
    button.classList.remove("busy");
  }
});

/* --------------------------------------------------------------- startup */
buildDays();
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refresh();
});
window.addEventListener("focus", () => refresh());
setTab(window.location.hash.replace("#", "") || "devices");
await refresh();
setInterval(refresh, 3000);
