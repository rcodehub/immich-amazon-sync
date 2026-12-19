// Dashboard client: polls /api/status and fills the page. All data goes in with
// textContent (never innerHTML), so nothing from the log can become markup.

const $ = (id) => document.getElementById(id);
const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
const uiBase = document.querySelector('script[src$="/web.js"]').src.replace(/web\.js$/, "");

let toastFn = null;
import(uiBase + "web/toast.js").then((m) => { toastFn = m.toast; }).catch(() => {});

function notify(title, description, type) {
  if (toastFn) {
    const fn = type && toastFn[type] ? toastFn[type] : toastFn;
    fn(title, { description });
  }
}

const TRIGGERS = {
  schedule: "Schedule",
  webhook: "Webhook (Immich)",
  "sync button": "Sync now button",
  "dry run button": "Dry run button",
  earlier: "Before the last container start",
};

function fmtTime(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "–";
  return d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

function fmtRelative(iso) {
  if (!iso) return "";
  const diff = (new Date(iso).getTime() - Date.now()) / 1000;
  const abs = Math.abs(diff);
  const rtf = new Intl.RelativeTimeFormat(undefined, { numeric: "auto" });
  if (abs < 60) return rtf.format(Math.round(diff), "second");
  if (abs < 3600) return rtf.format(Math.round(diff / 60), "minute");
  if (abs < 86400) return rtf.format(Math.round(diff / 3600), "hour");
  return rtf.format(Math.round(diff / 86400), "day");
}

function fmtDuration(seconds) {
  if (seconds == null) return "–";
  if (seconds < 60) return `${Math.round(seconds)} s`;
  const m = Math.floor(seconds / 60);
  if (m < 60) return `${m} min ${Math.round(seconds % 60)} s`;
  return `${Math.floor(m / 60)} h ${m % 60} min`;
}

const num = (v) => (typeof v === "number" ? v.toLocaleString() : "–");

function setFacts(dl, rows) {
  const nodes = [];
  for (const [term, value] of rows) {
    const dt = document.createElement("dt");
    dt.textContent = term;
    const dd = document.createElement("dd");
    dd.textContent = value;
    nodes.push(dt, dd);
  }
  dl.replaceChildren(...nodes);
}

function setDisabled(uiButton, disabled) {
  uiButton.toggleAttribute("disabled", disabled);
}

// The sign-in buttons stay disabled until the dialog components have loaded,
// so an early click never does nothing.
let dialogsReady = false;
Promise.all(["ui-dialog", "ui-dialog-close", "ui-alert-dialog", "ui-alert-dialog-close"]
  .map((tag) => customElements.whenDefined(tag))).then(() => {
  dialogsReady = true;
  if (lastStatus) renderAmazonLogin(lastStatus);
});

function renderAmazonLogin(s) {
  const info = s.amazon_login || {};
  const rows = [];
  if (info.active && info.valid !== false) {
    rows.push(["Signed in with", "Device login"]);
    if (info.device_name) rows.push(["Device", info.device_name]);
    if (info.registered_at) rows.push(["Since", fmtTime(info.registered_at)]);
  } else if (info.active) {
    rows.push(["Signed in with", "Device login (file unreadable)"]);
  } else {
    rows.push(["Signed in with", "Browser cookies"]);
  }
  if (info.marketplace) rows.push(["Marketplace", `amazon.${info.marketplace}`]);
  setFacts($("amazon-facts"), rows);
  const hint = !s.actions_enabled
    ? "Set DASHBOARD_PASSWORD to sign in to Amazon from here."
    : info.active
      ? "Cookies are fetched fresh before every run. Sign in again to replace this device."
      : "Browser cookies expire after days or weeks. Sign in once to stop copying them.";
  $("amazon-hint").textContent = hint;
  $("login-trigger-button").textContent = info.active ? "Sign in again" : "Sign in to Amazon";
  setDisabled($("login-trigger"), !s.actions_enabled || !dialogsReady);
  $("remove-trigger").hidden = !(info.active && s.actions_enabled && dialogsReady);
}

function render(s) {
  $("conn-error").hidden = true;
  renderAmazonLogin(s);
  const actions = s.actions_enabled;
  $("readonly-note").hidden = actions;
  $("logout-form").hidden = s.auth !== "password";
  const busy = s.running || !!s.pending || s.stopping;
  setDisabled($("btn-sync"), !actions || busy);
  setDisabled($("btn-dry"), !actions || busy);

  // header line
  let line;
  if (s.stopping) line = "Stopping…";
  else if (s.running) line = `Sync running${s.current_run.dry_run ? " (dry run)" : ""} since ${fmtTime(s.current_run.started_at)}`;
  else if (s.pending) line = `Sync queued, starts ${fmtRelative(s.pending.run_at)}`;
  else line = `Idle. Next sync ${fmtRelative(s.next_run_at)}`;
  $("state-line").textContent = line;

  // live progress
  const run = s.current_run;
  $("progress-card").hidden = !run;
  if (run) {
    const p = run.progress;
    const progress = $("progress");
    if (p && p.total) {
      progress.setAttribute("max", String(p.total));
      progress.setAttribute("value", String(p.done));
      $("progress-label").textContent = `Uploading ${num(p.done)} of ${num(p.total)} new photos`;
      $("progress-detail").textContent =
        `${num(p.uploaded)} uploaded · ${num(p.skipped)} skipped · ${num(p.errors)} errors so far`;
    } else {
      progress.removeAttribute("value");
      $("progress-label").textContent = run.phase === "finishing" ? "Finishing…" : "Checking Immich and Amazon…";
      $("progress-detail").textContent = run.dry_run ? "Dry run: nothing is uploaded or deleted." : "";
    }
    const amazonBusy = run.amazon_busy;
    if (amazonBusy) {  // Amazon answered "busy": the whole run waits, then goes on more slowly
      const left = Math.round((Date.parse(amazonBusy.since) + amazonBusy.wait * 1000 - Date.parse(s.server_time)) / 1000);
      $("progress-detail").textContent = `Amazon is busy (HTTP ${amazonBusy.code}): `
        + (left > 1 ? `trying again in ${left} s` : "trying again…") + ". The run slows down; nothing is lost.";
    }
  }

  // last run
  const last = s.last_run;
  const summary = (last && last.summary) || {};
  for (const el of document.querySelectorAll("[data-count]")) {
    const key = el.dataset.count;
    el.textContent = num(summary[key]);
    el.parentElement.toggleAttribute("data-alert", key === "errors" && summary.errors > 0);
  }
  const resultLine = $("result-line");
  if (s.running) {
    resultLine.dataset.result = "running";
    $("result-text").textContent = last ? `Running now · previous: ${last.result_text}` : "Running now";
  } else if (last) {
    resultLine.dataset.result = last.result;
    $("result-text").textContent = (last.dry_run ? "Dry run · " : "") + last.result_text;
  } else {
    resultLine.dataset.result = "none";
    $("result-text").textContent = "No run yet";
  }
  $("last-started").textContent = last ? `${fmtTime(last.started_at)} (${fmtRelative(last.started_at)})` : "–";
  $("last-duration").textContent = last ? fmtDuration(last.duration_seconds) : "–";
  $("last-code").textContent = last && last.exit_code != null ? String(last.exit_code) : "–";
  $("last-trigger").textContent = last ? TRIGGERS[last.trigger] || last.trigger || "–" : "–";

  // schedule
  const overdue = new Date(s.next_run_at).getTime() <= Date.now();
  $("next-run").textContent = overdue && (s.running || s.pending)
    ? "After the current run"
    : `${fmtTime(s.next_run_at)} (${fmtRelative(s.next_run_at)})`;
  $("interval").textContent = `Every ${s.interval_hours} h`;
  $("pending").textContent = s.pending
    ? `${TRIGGERS[s.pending.trigger] || s.pending.trigger}, starts ${fmtRelative(s.pending.run_at)}`
    : "Nothing";
  const w = s.upload_window;
  $("window").textContent = !w.configured ? "Always open"
    : w.invalid ? `Invalid setting: ${w.window}`
    : `${w.open ? "Open" : "Closed"} (${w.window}, ${w.timezone})`;
  $("webhook").textContent = s.webhook.enabled
    ? `On, waits ${s.webhook.debounce_seconds} s for more events`
    : s.webhook.problem ? "Off: secret too short" : "Off";

  // storage
  const names = { photo: "Photos", video: "Videos", other: "Other files" };
  const rows = Object.entries(s.storage).map(([k, v]) => [names[k] || k, `${num(v.count)} · ${v.size}`]);
  setFacts($("storage"), rows.length ? rows : [["Usage", "Not reported yet"]]);

  // errors
  const list = $("errors");
  const items = s.recent_errors.map((e) => {
    const li = document.createElement("li");
    const level = document.createElement("span");
    level.className = "level";
    level.dataset.level = e.level;
    level.textContent = e.level;
    const time = document.createElement("time");
    time.textContent = e.time || "last run";
    const msg = document.createElement("span");
    msg.className = "msg";
    msg.textContent = e.message;
    li.append(level, time, msg);
    return li;
  });
  list.replaceChildren(...items);
  $("errors-empty").hidden = items.length > 0;
  $("error-count").textContent = items.length ? String(items.length) : "";

  // settings
  setFacts($("settings"), s.settings.map((x) => [x.name, x.value]));

  if (s.log) {
    const pre = $("log");
    const text = s.log.join("\n") || "The log is empty.";
    if (pre.textContent !== text) pre.textContent = text;
  }
}

let timer = null;
let lastStatus = null;

function logTabActive() {
  return $("tabs").value === "log" || $("tabs").getAttribute("value") === "log";
}

async function refresh() {
  clearTimeout(timer);
  try {
    const url = logTabActive() ? "/api/status?log=1&lines=300" : "/api/status";
    const res = await fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } });
    if (res.status === 401) { window.location.href = "/login"; return; }
    if (!res.ok) throw new Error(String(res.status));
    lastStatus = await res.json();
    render(lastStatus);
  } catch (e) {
    $("conn-error").hidden = false;
  }
  const fast = lastStatus && (lastStatus.running || lastStatus.pending);
  timer = setTimeout(refresh, document.hidden ? 30000 : fast ? 2000 : 10000);
}

async function startSync(dryRun) {
  setDisabled($("btn-sync"), true);
  setDisabled($("btn-dry"), true);
  try {
    const res = await fetch("/api/sync", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ dry_run: dryRun }),
    });
    const body = await res.json().catch(() => ({}));
    if (res.status === 202) notify(dryRun ? "Dry run started" : "Sync started", "Progress shows below.", "success");
    else if (res.status === 409) notify("Already running", "Wait for the current sync to finish.", "warning");
    else notify("Could not start", body.error || `HTTP ${res.status}`, "error");
  } catch (e) {
    notify("Could not start", "The dashboard server did not answer.", "error");
  }
  refresh();
}

async function postJSON(url, data) {
  const res = await fetch(url, {
    method: "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: JSON.stringify(data || {}),
  });
  const body = await res.json().catch(() => ({}));
  return { res, body };
}

// Amazon sign-in dialog
const loginField = $("login-field");
const loginAddress = $("login-address");
const loginLink = $("login-link");
let loginError = null;

function showLoginError(message) {
  if (!loginError) {
    loginError = document.createElement("ui-field-error");
    loginError.setAttribute("match", "true");
  }
  loginError.textContent = message;
  loginField.append(loginError);
  loginField.invalid = true;
}

function clearLoginError() {
  if (loginError) loginError.remove();
  loginField.invalid = undefined;
}

function setLoginLink(url, label) {
  if (url) {
    loginLink.href = url;
    loginLink.removeAttribute("aria-disabled");
  } else {
    loginLink.href = "#";
    loginLink.setAttribute("aria-disabled", "true");
  }
  loginLink.textContent = label;
}

async function startAmazonLogin() {
  clearLoginError();
  loginAddress.value = "";
  $("login-market").textContent = "";
  setLoginLink(null, "Preparing sign-in…");
  try {
    const { res, body } = await postJSON("/api/amazon-login/start");
    if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
    setLoginLink(body.url, "Open Amazon sign-in ↗");
    $("login-market").textContent = `amazon.${body.marketplace}`;
  } catch (e) {
    setLoginLink(null, "Could not prepare the sign-in");
    showLoginError(e.message);
  }
}

Promise.all(["ui-dialog", "ui-dialog-close"].map((tag) => customElements.whenDefined(tag))).then(() => {
  $("login-dialog").addEventListener("openchange", (event) => {
    if (event.detail.value === true) startAmazonLogin();
  });
  loginAddress.addEventListener("input", clearLoginError);
  // `action` on the Close part: waitUntil keeps the dialog open while the request runs,
  // and a rejected promise keeps it open (with the error shown in the field).
  $("login-finish").addEventListener("action", (event) => event.detail.waitUntil(finishAmazonLogin()));
});

async function finishAmazonLogin() {
  const address = loginAddress.value.trim();
  if (!address) {
    showLoginError("Paste the address of the Amazon page first.");
    throw new Error("empty");
  }
  clearLoginError();
  let result;
  try {
    result = await postJSON("/api/amazon-login/finish", { address });
  } catch (e) {
    showLoginError("The dashboard server did not answer.");
    throw e;
  }
  const { res, body } = result;
  if (!res.ok) {
    showLoginError(body.error || `HTTP ${res.status}`);
    if (res.status === 502 || /expired|not started/i.test(body.error || "")) startAmazonLogin();
    throw new Error(body.error || "failed");
  }
  notify("Signed in to Amazon", `Device “${body.device_name}” saved. The next run uses it.`, "success");
  for (const note of body.notes || []) notify("Previous device", note, "info");
  refresh();
}

Promise.all(["ui-alert-dialog", "ui-alert-dialog-close"].map((tag) => customElements.whenDefined(tag))).then(() => {
  $("remove-confirm").addEventListener("action", (event) => event.detail.waitUntil(removeAmazonLogin()));
});

async function removeAmazonLogin() {
  const { res, body } = await postJSON("/api/amazon-login/remove");
  if (!res.ok) {
    notify("Could not remove the device login", body.error || `HTTP ${res.status}`, "error");
    throw new Error(body.error || "failed");
  }
  notify(body.status === "ok" ? "Device login removed" : "Device login removed here", body.message,
    body.status === "ok" ? "success" : "warning");
  refresh();
}

$("btn-sync").querySelector("button").addEventListener("click", () => startSync(false));
$("btn-dry").querySelector("button").addEventListener("click", () => startSync(true));
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

customElements.whenDefined("ui-tabs").then(() => {
  $("tabs").addEventListener("valuechange", () => setTimeout(refresh, 0));
});

// theme picker
const themeControl = $("theme");
let saved = "system";
try { saved = localStorage.getItem("ias-theme") || "system"; } catch (e) { /* ignore */ }
themeControl.setAttribute("default-value", saved);
customElements.whenDefined("ui-segmented-control").then(() => {
  themeControl.addEventListener("valuechange", (event) => {
    const value = event.detail.value;
    if (value === "light" || value === "dark") document.documentElement.dataset.theme = value;
    else delete document.documentElement.dataset.theme;
    try { localStorage.setItem("ias-theme", value); } catch (e) { /* ignore */ }
  });
});

refresh();
