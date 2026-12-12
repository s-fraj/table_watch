"use strict";
/* TableWatch web app (PWA). Vanilla JS, no build step. Roles: owner | manager (waiters use join.html). */

const $ = (s, el = document) => el.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const store = {
  get(k) { try { return localStorage.getItem(k); } catch (_) { return null; } },
  set(k, v) { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch (_) {} },
};
const S = { view: store.get("tw_view") || "cards", token: store.get("tw_token"), me: null, locs: [], loc: null, ws: null, floor: null, skew: 0, timers: [], notes: [] };

async function api(path, method = "GET", body) {
  const r = await fetch("/api" + path, {
    method, headers: { "Content-Type": "application/json", ...(S.token ? { Authorization: "Bearer " + S.token } : {}) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (r.status === 401 && S.token) { logout(); throw new Error("Session expired"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : (data.detail?.[0]?.msg || "Request failed"));
  return data;
}
function logout() { store.set("tw_token", null); S.token = null; S.me = null; closeWs(); location.hash = "#/login"; render(); }
function toast(msg, ms = 6000) {
  const t = document.createElement("div"); t.className = "toast"; t.textContent = msg; document.body.appendChild(t);
  setTimeout(() => t.remove(), ms);
}
const isOwner = () => S.me?.role === "owner";
const curLoc = () => S.locs.find(l => l.id === S.loc);
const fmt = s => { s = Math.max(0, Math.floor(s)); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(x).padStart(2, "0")}` : `${m}:${String(x).padStart(2, "0")}`; };
const nowMs = () => Date.now() + S.skew;
const ago = iso => { if (!iso) return "never"; const s = (nowMs() - Date.parse(iso)) / 1000; return s < 90 ? `${Math.round(s)}s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`; };
const VIEWS = {};
const STATE_LABEL = { free: "Free", seated: "Seated", served: "Served", dirty: "Needs cleaning" };

function clearTimers() { S.timers.forEach(clearInterval); S.timers = []; }
function every(fn, ms) { S.timers.push(setInterval(fn, ms)); }
function closeWs() { if (S.ws) { S.ws.onclose = null; S.ws.close(); S.ws = null; } }

// ------------------------------------------------------------------ shell
const TABS = [
  ["floor", "Live floor"], ["reports", "Reports"], ["setup", "Cameras & tables"], ["settings", "Settings"],
  ["team", "Team"], ["activity", "Activity"], ["security", "My account"], ["overview", "All locations", "owner"],
];
function shell(active, inner) {
  const tabs = TABS.filter(t => !t[2] || (t[2] === "owner" && isOwner()))
    .map(([k, n]) => `<a href="#/${k}" class="${k === active ? "on" : ""}">${n}</a>`).join("");
  const opts = S.locs.map(l => `<option value="${l.id}" ${l.id === S.loc ? "selected" : ""}>${esc(l.name)}</option>`).join("");
  $("#app").innerHTML = `
    <header class="top"><div class="wrap">
      <div class="bar">
        <span class="brand">TableWatch</span>
        ${S.locs.length > 1 || isOwner() ? `<select id="locsel" style="max-width:220px">${opts}</select>` : `<span class="muted">${esc(curLoc()?.name || "")}</span>`}
        <span class="spacer"></span>
        <span class="muted small">${esc(S.me.name || S.me.email)} · <b>${S.me.role}</b></span>
        <button class="small" id="logout">Sign out</button>
      </div>
      <nav class="tabs">${tabs}</nav>
    </div></header>
    ${banners(active)}
    <main class="wrap" id="main">${inner}</main>`;
  $("#logout").onclick = logout;
  const rv = $("#resendv"); if (rv) rv.onclick = async () => { try { await api("/auth/resend-verification", "POST"); toast("Verification e-mail sent. Check your inbox."); } catch (e) { toast(e.message); } };
  const sel = $("#locsel");
  if (sel) sel.onchange = () => { S.loc = +sel.value; store.set("tw_loc", S.loc); render(); };
}

function banners(active) {
  const m = S.me, out = [];
  if (m && !m.email_verified) out.push(`<div class="banner warn">Please confirm your e-mail address (we sent you a link). <button class="small" id="resendv">Send it again</button></div>`);
  if (m && m.mfa_recommended && active !== "security") out.push(`<div class="banner">Protect this account with two-factor sign-in. <a href="#/security">Set it up (2 minutes)</a></div>`);
  return out.length ? `<div class="wrap" style="padding-bottom:0">${out.join("")}</div>` : "";
}

// ------------------------------------------------------------------ auth
function hashQuery() { return new URLSearchParams((location.hash.split("?")[1] || "")); }
function viewAuth(mode = "login", extra = {}) {
  clearTimers(); closeWs();
  const tabs = mode === "login" || mode === "register" ? `<div class="seg"><button data-m="login" class="${mode === "login" ? "on" : ""}">Sign in</button>
      <button data-m="register" class="${mode === "register" ? "on" : ""}">Create restaurant</button></div>` : "";
  let body = "";
  if (mode === "mfa") body = `<h2>Two-factor code</h2><p class="muted small">Open your authenticator app and type the 6-digit code. Lost your phone? Use one of your recovery codes.</p>
      <label>Code</label><input name="code" required autocomplete="one-time-code" inputmode="numeric" autofocus>`;
  else if (mode === "forgot") body = `<h2>Reset your password</h2><p class="muted small">Enter your e-mail. If an account exists we'll send a reset link.</p>
      <label>Email</label><input name="email" type="email" required autocomplete="username">`;
  else if (mode === "reset") body = `<h2>Choose a new password</h2><label>New password (8+ characters)</label>
      <input name="password" type="password" required minlength="8" autocomplete="new-password">`;
  else body = `${mode === "register" ? `<label>Restaurant name</label><input name="restaurant" required><label>Your name</label><input name="name">` : ""}
      <label>Email</label><input name="email" type="email" required autocomplete="username">
      <label>Password ${mode === "register" ? "(8+ characters)" : ""}</label>
      <input name="password" type="password" required minlength="${mode === "register" ? 8 : 1}" autocomplete="${mode === "register" ? "new-password" : "current-password"}">`;
  const btn = { login: "Sign in", register: "Create account (you become the owner)", mfa: "Verify", forgot: "Send reset link", reset: "Save new password" }[mode];
  $("#app").innerHTML = `
  <div class="wrap"><div class="login card">
    <h1>TableWatch</h1><p class="muted">Know every table's status before guests have to ask.</p>${tabs}
    <form id="f">${body}<div class="err" id="err"></div><div class="ok" id="okm"></div>
      <p><button class="primary" style="width:100%">${btn}</button></p>
      ${mode === "login" ? `<p class="small"><a href="#/forgot">Forgot your password?</a></p>` : ""}
      ${mode === "forgot" || mode === "mfa" || mode === "reset" ? `<p class="small"><a href="#/login">Back to sign in</a></p>` : ""}
    </form></div></div>`;
  document.querySelectorAll(".seg button").forEach(b => b.onclick = () => { location.hash = "#/" + b.dataset.m; viewAuth(b.dataset.m); });
  const finish = r => { S.token = r.token; store.set("tw_token", r.token); S.me = null; location.hash = "#/floor"; return boot(); };
  $("#f").onsubmit = async e => {
    e.preventDefault();
    const d = Object.fromEntries(new FormData(e.target));
    try {
      if (mode === "mfa") return finish(await api("/auth/mfa", "POST", { mfa_token: extra.mfa_token, code: d.code }));
      if (mode === "forgot") { await api("/auth/forgot", "POST", d); $("#okm").textContent = "If that address has an account, a reset link is on its way."; return; }
      if (mode === "reset") { await api("/auth/reset", "POST", { token: hashQuery().get("token") || "", password: d.password });
        $("#okm").textContent = "Password changed. You can sign in now."; setTimeout(() => { location.hash = "#/login"; viewAuth("login"); }, 1200); return; }
      const r = await api(mode === "login" ? "/auth/login" : "/auth/register", "POST", d);
      if (r.mfa_required) return viewAuth("mfa", { mfa_token: r.mfa_token });
      await finish(r);
    } catch (x) { $("#err").textContent = x.message; }
  };
}
async function viewVerify() {
  clearTimers(); closeWs();
  $("#app").innerHTML = `<div class="wrap"><div class="login card"><h1>TableWatch</h1><p id="vm" class="muted">Confirming your e-mail…</p><p><a href="#/floor">Continue</a></p></div></div>`;
  try { await api("/auth/verify", "POST", { token: hashQuery().get("token") || "" }); $("#vm").textContent = "E-mail confirmed ✓"; if (S.me) S.me.email_verified = true; }
  catch (e) { $("#vm").innerHTML = `<span class="err">${esc(e.message)}</span>`; }
}

// ------------------------------------------------------------------ live floor
async function viewFloor() {
  shell("floor", `<div id="fl"><p class="muted">Loading…</p></div>
    <div class="card"><h2>Recent alerts</h2><ul class="alerts" id="alerts"><li class="muted">No alerts yet.</li></ul></div>`);
  S.notes = (await api(`/locations/${S.loc}/notifications`)).slice(0, 8);
  drawAlerts();
  const myLoc = S.loc;
  const connect = () => {
    if (S.loc !== myLoc || location.hash !== "#/floor") return;
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/${myLoc}?token=${encodeURIComponent(S.token)}`);
    S.ws = ws;
    ws.onmessage = ev => {
      const m = JSON.parse(ev.data);
      if (m.type === "floor") { S.floor = m.data; S.skew = Date.parse(m.data.server_time) - Date.now(); drawFloor(); }
      if (m.type === "notification") { toast(m.data.message); S.notes.unshift(m.data); S.notes = S.notes.slice(0, 8); drawAlerts(); drawFloor(); }
    };
    ws.onclose = () => setTimeout(connect, 2000);
  };
  closeWs(); connect();
  every(tickTimers, 1000);
}

function drawAlerts() {
  const el = $("#alerts"); if (!el) return;
  el.innerHTML = S.notes.length ? S.notes.map(n => `<li>${n.kind === "clean" ? "🧽" : "🔔"} ${esc(n.message)} <span class="muted small">· ${ago(n.ts)}</span></li>`).join("")
    : `<li class="muted">No alerts yet.</li>`;
}

function drawFloor() {
  const f = S.floor, el = $("#fl"); if (!f || !el) return;
  const loc = curLoc();
  const edgeOk = f.edge_last_seen && (nowMs() - Date.parse(f.edge_last_seen)) < 60000;
  const nf = f.next_free ? `${esc(f.next_free.table)}${f.next_free.area ? " (" + esc(f.next_free.area) + ")" : ""} in ~${Math.max(1, Math.round(f.next_free.eta_s / 60))} min` : (f.counts.free ? "tables available" : "—");
  const byArea = {};
  f.tables.forEach(t => (byArea[t.area || "Tables"] ||= []).push(t));
  el.innerHTML = `
    <div class="stats">
      <div class="stat"><b style="color:var(--free)">${f.counts.free}</b><span>free</span></div>
      <div class="stat"><b style="color:var(--busy)">${f.counts.occupied}</b><span>occupied</span></div>
      <div class="stat"><b style="color:var(--dirty)">${f.counts.dirty}</b><span>to clean</span></div>
      <div class="stat"><b>${f.queue.count}</b><span>waiting at the door</span></div>
      <div class="stat"><b style="font-size:1.05rem;line-height:2rem">${nf}</b><span>next table free (avg stay ${f.avg_dwell_min} min)</span></div>
    </div>
    <p class="small">${edgeOk ? `<span class="pill ok">Camera box online</span>` : `<span class="pill failed">Camera box offline</span> <span class="muted">last seen ${ago(f.edge_last_seen)} — table status may be out of date</span>`}
      <span class="muted"> Waiter alert after ${loc?.wait_alert_min} min without service.</span>
      ${f.auto_status ? `<span class="pill ok">Auto served/cleaned on</span>` : ""}</p>
    <div class="seg" style="max-width:260px;margin-top:14px"><button data-v="cards" class="${S.view !== "map" ? "on" : ""}">Cards</button><button data-v="map" class="${S.view === "map" ? "on" : ""}">Floor map</button></div>
    ${!f.tables.length ? `<div class="card">No tables yet. Go to <a href="#/setup">Cameras &amp; tables</a> to add a camera and draw table zones.</div>`
      : S.view === "map" ? mapHtml(f) : Object.entries(byArea).map(([a, ts]) => `<div class="area">${esc(a)}</div><div class="grid">${ts.map(t => tileHtml(t)).join("")}</div>`).join("")}`;
  el.querySelectorAll("[data-v]").forEach(b => b.onclick = () => { S.view = b.dataset.v; store.set("tw_view", S.view); drawFloor(); });
  el.querySelectorAll("[data-wrong]").forEach(b => b.onclick = () => askTruth(f.tables.find(t => t.id === +b.dataset.wrong)));
  el.querySelectorAll("[data-act]").forEach(b => b.onclick = async () => {
    b.disabled = true;
    try { await api(`/tables/${b.dataset.id}/${b.dataset.act}`, "POST"); } catch (e) { toast(e.message); }
  });
  tickTimers();
}
// Floor map: tables placed where they really are. Unplaced tables get an automatic grid position.
function gridPos(n, i) {   // default place for the i-th of n tables inside the 16:9 map
  const cols = Math.max(1, Math.ceil(Math.sqrt(n * 16 / 9))), rows = Math.ceil(n / cols);
  const cw = 0.94 / cols, ch = 0.92 / rows;
  return { x: 0.03 + (i % cols) * cw, y: 0.04 + Math.floor(i / cols) * ch, w: Math.min(0.17, cw * 0.82), h: Math.min(0.24, ch * 0.82) };
}
function mapHtml(f) {
  const un = f.tables.filter(t => t.x == null), pos = {};
  f.tables.forEach((t, i) => { pos[t.id] = t.x != null ? t : gridPos(f.tables.length, i); });
  return `<div class="fmap" style="aspect-ratio:16/9">${f.tables.map(t => {
    const p = pos[t.id];
    return tileHtml(t, `left:${p.x * 100}%;top:${p.y * 100}%;width:${p.w * 100}%;height:${p.h * 100}%`, true);
  }).join("")}</div>${un.length ? `<p class="muted small">Some tables have no map position yet — arrange them in <a href="#/setup">Cameras &amp; tables → Floor map</a>.</p>` : ""}`;
}
function askTruth(t) {
  if (!t) return;
  const ov = document.createElement("div"); ov.className = "modal";
  ov.innerHTML = `<div class="card"><h2>${esc(t.name)}: what is it really?</h2>
    <p class="muted small">The system says <b>${STATE_LABEL[t.state]}</b>. Pick the truth — the table is fixed now, and the camera box saves a picture so the detection can be tuned.</p>
    <div class="row">${["free", "seated", "served", "dirty"].map(x => `<div><button style="width:100%" data-s="${x}" ${x === t.state ? "disabled" : ""}>${STATE_LABEL[x]}</button></div>`).join("")}</div>
    <p><button class="small" id="cx">Cancel</button></p></div>`;
  document.body.appendChild(ov);
  ov.onclick = e => { if (e.target === ov) ov.remove(); };
  $("#cx", ov).onclick = () => ov.remove();
  ov.querySelectorAll("[data-s]").forEach(b => b.onclick = async () => {
    try { await api(`/tables/${t.id}/correct`, "POST", { true_state: b.dataset.s }); toast("Fixed. Thank you — this helps the system learn.", 3500); ov.remove(); }
    catch (e) { toast(e.message); }
  });
}
function tileHtml(t, style, compact) {
  const auto = S.floor?.auto_status;
  const acts = [];
  if (t.state === "seated") acts.push(`<button class="small" data-act="served" data-id="${t.id}">Served</button>`);
  if (t.state === "dirty") acts.push(`<button class="small" data-act="cleaned" data-id="${t.id}">Cleaned</button>`);
  acts.push(`<button class="small" data-wrong="${t.id}" title="The status shown is wrong">Wrong?</button>`);
  const since = t.state === "dirty" ? t.since : t.seated_at;
  return `<div class="tbl ${t.state}${compact ? " onmap" : ""}${t.shape === "round" ? " round" : ""}" ${style ? `style="${style}"` : ""} data-since="${since || ""}" data-state="${t.state}" data-served="${t.served_at ? 1 : 0}">
    <div class="nm"><span>${esc(t.name)}</span>${auto && t.dishes != null ? `<span class="muted small" title="Items the camera sees on the table (setting when seated: ${t.dish_baseline ?? 0})">🍽 ${t.dishes}</span>` : ""}</div><div class="st">${STATE_LABEL[t.state]}</div>
    <div class="tm" data-tm>${t.state === "free" ? "" : "0:00"}</div><div class="acts">${acts.join("")}</div></div>`;
}
function tickTimers() {
  const wait = (curLoc()?.wait_alert_min || 5) * 60;
  document.querySelectorAll(".tbl[data-since]").forEach(el => {
    const since = el.dataset.since; if (!since || el.dataset.state === "free") return;
    const s = (nowMs() - Date.parse(since)) / 1000;
    el.querySelector("[data-tm]").textContent = fmt(s);
    el.classList.toggle("alert", el.dataset.state === "seated" && s >= wait);
  });
}

// ------------------------------------------------------------------ setup: cameras + zone editor
const Z = { cam: null, pts: [], tables: [], img: null };
async function viewSetup() {
  shell("setup", `
  <div class="card"><h2>Find cameras automatically</h2>
    <p class="muted small">The camera box scans the restaurant network for ONVIF cameras (most IP/CCTV cameras). You only type the camera's username and password.</p>
    <div id="disc"></div></div>
  <div class="card"><h2>1. Cameras</h2>
    <p class="muted small">Use any IP/CCTV camera that gives an <b>RTSP</b> address (e.g. <code>rtsp://user:pass@192.168.1.20:554/stream1</code>).
    For a test, use a phone camera app (like "IP Webcam": <code>http://PHONE-IP:8080/video</code>), a video file path on the camera box, or <code>0</code> for a USB webcam.
    The camera box (running at the restaurant) tests it and sends back a picture.</p>
    <div id="cams"></div>
    <form id="camf" class="row" style="margin-top:12px">
      <div><label>Name</label><input name="name" placeholder="Main room" required></div>
      <div style="flex:3 1 280px"><label>Address (RTSP / http / file / 0)</label><input name="url" placeholder="rtsp://user:pass@192.168.1.20:554/stream1" required></div>
      <div class="fit"><button class="primary">Add &amp; test</button></div>
    </form><div class="err" id="camerr"></div></div>
  <div class="card"><h2>2. Draw table zones</h2>
    <p class="muted small">Pick a camera, click around a table (include its chairs) to outline it, then press <b>Finish zone</b>. Draw a <b>queue</b> zone around the waiting area at the door.</p>
    <div class="row"><div><label>Camera</label><select id="zcam"></select></div></div>
    <div id="zbox" style="margin-top:12px"></div></div>
  <div class="card"><h2>Tables &amp; zones</h2><div id="tbls"></div></div>
  <div class="card"><h2>3. Floor map</h2>
    <p class="muted small">Arrange the tables the way the room really looks. Drag a table to move it. Waiters and managers can then watch a live map instead of a list.</p>
    <div id="layoutbox"></div></div>`);
  $("#camf").onsubmit = async e => {
    e.preventDefault();
    try { await api(`/locations/${S.loc}/cameras`, "POST", Object.fromEntries(new FormData(e.target))); e.target.reset(); $("#camerr").textContent = ""; await loadCams(); }
    catch (x) { $("#camerr").textContent = x.message; }
  };
  await loadCams(); await loadTables();
  discoveryUI(); layoutEditor();
  every(async () => { if (S.cams?.some(c => c.status === "testing")) await loadCams(true); }, 2000);
}
async function loadCams(soft) {
  S.cams = await api(`/locations/${S.loc}/cameras`);
  const el = $("#cams"); if (!el) return;
  el.innerHTML = S.cams.length ? `<table class="list"><tr><th>Camera</th><th>Address</th><th>Status</th><th></th></tr>${S.cams.map(c => `
    <tr><td><b>${esc(c.name)}</b></td><td class="muted small">${esc(c.url)}</td>
    <td><span class="pill ${c.status}">${c.status === "ok" ? "Working" : c.status === "failed" ? "Failed" : c.status === "testing" ? "Testing…" : "Not tested"}</span>
      ${c.status_msg ? `<div class="small err">${esc(c.status_msg)}</div>` : ""}</td>
    <td style="text-align:right;white-space:nowrap"><button class="small" data-t="${c.id}">Test</button>
      ${isOwner() ? `<button class="small danger" data-d="${c.id}">Delete</button>` : ""}</td></tr>`).join("")}</table>`
    : `<p class="muted">No cameras yet.</p>`;
  el.querySelectorAll("[data-t]").forEach(b => b.onclick = async () => { await api(`/cameras/${b.dataset.t}/test`, "POST"); loadCams(); });
  el.querySelectorAll("[data-d]").forEach(b => b.onclick = async () => {
    if (confirm("Delete this camera? Its table zones will be unlinked.")) { await api(`/cameras/${b.dataset.d}`, "DELETE"); await loadCams(); await loadTables(); }
  });
  const sel = $("#zcam"); if (!sel) return;
  const keep = sel.value;
  sel.innerHTML = S.cams.map(c => `<option value="${c.id}">${esc(c.name)}${c.has_snapshot ? "" : " (no picture yet)"}</option>`).join("");
  if (keep) sel.value = keep;
  sel.onchange = () => { Z.pts = []; showZoneEditor(); };
  const cur = S.cams.find(c => c.id === +sel.value);
  if (cur && (!soft || Z.snap !== cur.snapshot_at)) { Z.snap = cur.snapshot_at; showZoneEditor(); }
}
async function loadTables() {
  Z.tables = await api(`/locations/${S.loc}/tables`);
  const el = $("#tbls"); if (!el) return;
  el.innerHTML = Z.tables.length ? `<table class="list"><tr><th>Name</th><th>Area</th><th>Type</th><th>Camera</th><th title="The table number your cash register uses">POS table no.</th><th></th></tr>${Z.tables.map(t => `
    <tr><td><b>${esc(t.name)}</b></td><td>${esc(t.area)}</td><td>${t.kind === "queue" ? "Queue zone" : "Table"}</td>
    <td class="muted">${esc(S.cams?.find(c => c.id === t.camera_id)?.name || "—")}</td>
    <td>${t.kind === "table" ? `<input data-pos="${t.id}" value="${esc(t.pos_ref)}" placeholder="${esc(t.name)}" style="width:90px;min-height:32px">` : ""}</td>
    <td style="text-align:right"><button class="small danger" data-del="${t.id}">Delete</button></td></tr>`).join("")}</table>` : `<p class="muted">No zones yet.</p>`;
  el.querySelectorAll("[data-pos]").forEach(i => i.onchange = async () => { try { await api(`/tables/${i.dataset.pos}`, "PATCH", { pos_ref: i.value.trim() }); toast("Saved", 1500); } catch (e) { toast(e.message); } });
  el.querySelectorAll("[data-del]").forEach(b => b.onclick = async () => {
    if (confirm("Delete this zone and its history?")) { await api(`/tables/${b.dataset.del}`, "DELETE"); await loadTables(); drawZones(); }
  });
  drawZones();
}
async function showZoneEditor() {
  const box = $("#zbox"), sel = $("#zcam"); if (!box || !sel?.value) { if (box) box.innerHTML = `<p class="muted">Add a camera first.</p>`; return; }
  const cam = S.cams.find(c => c.id === +sel.value);
  if (!cam?.has_snapshot) { box.innerHTML = `<p class="muted">Waiting for the camera box to send a picture… (is it running? Press Test on the camera.)</p>`; return; }
  let url;
  try {
    const r = await fetch(`/api/cameras/${cam.id}/snapshot`, { headers: { Authorization: "Bearer " + S.token } });
    url = URL.createObjectURL(await r.blob());
  } catch (_) { return; }
  box.innerHTML = `<div class="stage"><img id="zimg" src="${url}" alt="camera view"><canvas id="zc"></canvas></div>
    <form id="zf" class="row" style="margin-top:12px">
      <div><label>Name</label><input name="name" placeholder="T05" required></div>
      <div><label>Place (shown to waiters)</label><input name="area" placeholder="Terrace"></div>
      <div><label>Type</label><select name="kind"><option value="table">Table</option><option value="queue">Queue zone (door)</option></select></div>
      <div class="fit"><button type="button" id="zundo">Undo point</button></div>
      <div class="fit"><button class="primary">Finish zone</button></div>
    </form><div class="err" id="zerr"></div>`;
  const img = $("#zimg"), cv = $("#zc");
  const fit = () => { cv.width = img.clientWidth; cv.height = img.clientHeight; drawZones(); };
  img.onload = fit; window.onresize = fit; if (img.complete) fit();
  cv.onclick = e => { const r = cv.getBoundingClientRect(); Z.pts.push([(e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height]); drawZones(); };
  $("#zundo").onclick = () => { Z.pts.pop(); drawZones(); };
  $("#zf").onsubmit = async e => {
    e.preventDefault();
    if (Z.pts.length < 3) { $("#zerr").textContent = "Click at least 3 points around the table first."; return; }
    const d = Object.fromEntries(new FormData(e.target));
    try {
      await api(`/locations/${S.loc}/tables`, "POST", { ...d, camera_id: cam.id, polygon: Z.pts });
      Z.pts = []; e.target.reset(); $("#zerr").textContent = ""; await loadTables();
    } catch (x) { $("#zerr").textContent = x.message; }
  };
}
function drawZones() {
  const cv = $("#zc"), sel = $("#zcam"); if (!cv || !sel) return;
  const g = cv.getContext("2d"), W = cv.width, H = cv.height; g.clearRect(0, 0, W, H);
  const poly = (pts, stroke, fill, label) => {
    if (!pts.length) return;
    g.beginPath(); pts.forEach(([x, y], i) => i ? g.lineTo(x * W, y * H) : g.moveTo(x * W, y * H));
    if (fill) { g.closePath(); g.fillStyle = fill; g.fill(); }
    g.strokeStyle = stroke; g.lineWidth = 2.5; g.stroke();
    pts.forEach(([x, y]) => { g.beginPath(); g.arc(x * W, y * H, 4, 0, 7); g.fillStyle = stroke; g.fill(); });
    if (label) { g.font = "bold 13px system-ui"; g.fillStyle = "#fff"; g.strokeStyle = "#000"; g.lineWidth = 3;
      g.strokeText(label, pts[0][0] * W + 6, pts[0][1] * H - 6); g.fillText(label, pts[0][0] * W + 6, pts[0][1] * H - 6); }
  };
  Z.tables.filter(t => t.camera_id === +sel.value && t.polygon.length).forEach(t =>
    poly(t.polygon, t.kind === "queue" ? "#f59e0b" : "#22c55e", t.kind === "queue" ? "#f59e0b33" : "#22c55e33", t.name));
  poly(Z.pts, "#3b82f6", null);
}

// ------------------------------------------------------------------ settings
async function viewSettings() {
  const loc = (await api("/locations")).find(l => l.id === S.loc); S.locs = S.locs.map(l => l.id === loc.id ? loc : l);
  const own = isOwner();
  shell("settings", `
  <div class="card"><h2>Alert rules</h2><form id="rules">
    <div class="row">
      <div><label>Waiter alert after (minutes seated, not served)</label><input name="wait_alert_min" type="number" step="any" min="0.1" value="${loc.wait_alert_min}"></div>
      <div><label>Cleaning alert after (minutes empty, not cleaned)</label><input name="clean_alert_min" type="number" step="any" min="0.1" value="${loc.clean_alert_min}"></div>
      <div><label>Typical stay (min) — used until history builds up</label><input name="default_dwell_min" type="number" step="any" min="1" value="${loc.default_dwell_min}"></div>
    </div>
    <div class="row">
      <div><label>Seconds sitting before a table counts as occupied</label><input name="seat_confirm_s" type="number" min="0" value="${loc.seat_confirm_s}"></div>
      <div><label>Seconds empty before a table counts as vacated</label><input name="leave_confirm_s" type="number" min="0" value="${loc.leave_confirm_s}"></div>
    </div>
    <h3 style="margin-top:18px">Automatic served / cleaned (AI looks at the dishes)</h3>
    <label class="chk" style="font-size:1rem"><input type="checkbox" name="auto_status" ${loc.auto_status ? "checked" : ""}> Let the camera mark tables <b>served</b> and <b>cleaned</b> by itself</label>
    <p class="muted small">Served = new cups/plates/bottles appeared on the table after guests sat down. Cleaned = the table is back to how it was before they sat.
    Keep the Served / Cleaned buttons as a fallback. Turn this on only after you've checked it against a real day of service.</p>
    <div class="row">
      <div><label>Served when this many new items appear</label><input name="auto_served_items" type="number" min="1" value="${loc.auto_served_items}"></div>
      <div><label>Cleaned when the table has been clear for (seconds)</label><input name="auto_clean_wait_s" type="number" min="0" value="${loc.auto_clean_wait_s}"></div>
    </div>
    <details style="margin-top:14px"><summary><b>Detection tuning (advanced)</b></summary>
      <p class="muted small">Lower confidence = the camera notices more people/items but makes more mistakes. Change one value at a time and watch the live floor for a day.
      The "This was wrong" button builds the evidence you need.</p>
      <div class="row">
        <div><label>Person confidence (0.05–0.95)</label><input name="det_conf" type="number" step="any" min="0.05" max="0.95" value="${loc.det_conf}"></div>
        <div><label>Item (cup/plate) confidence</label><input name="dish_conf" type="number" step="any" min="0.05" max="0.95" value="${loc.dish_conf}"></div>
        <div><label>Still-person window (seconds)</label><input name="still_window_s" type="number" step="any" min="2" max="120" value="${loc.still_window_s}"></div>
        <div><label>Max movement to count as sitting</label><input name="still_max_move" type="number" step="any" min="0.01" max="0.5" value="${loc.still_max_move}"></div>
      </div></details>
    <p><button class="primary">Save rules</button> <span id="ok1" class="muted"></span></p><div class="err" id="e1"></div></form></div>
  ${own ? `<div class="card" id="poscard"><h2>Cash register (POS) connection</h2><p class="muted">Loading…</p></div>` : ""}
  <div class="card"><h2>Restaurant profile ${own ? "" : `<span class="pill">owner only</span>`}</h2>
    <form id="prof"><div class="row">
      <div><label>Name</label><input name="name" value="${esc(loc.name)}" ${own ? "" : "disabled"}></div>
      <div><label>Address</label><input name="address" value="${esc(loc.address)}" ${own ? "" : "disabled"}></div>
      <div><label>Timezone (e.g. Africa/Lagos)</label><input name="tz" value="${esc(loc.tz)}" ${own ? "" : "disabled"}></div>
    </div><div class="row">
      <div><label>Opens at (hour, 0-23)</label><input name="open_hour" type="number" min="0" max="23" value="${loc.open_hour}" ${own ? "" : "disabled"}></div>
      <div><label>Closes at (hour, 1-24)</label><input name="close_hour" type="number" min="1" max="24" value="${loc.close_hour}" ${own ? "" : "disabled"}></div>
    </div><p class="muted small">Opening hours decide which hours count as "empty" in reports.</p>
    ${own ? `<p><button class="primary">Save profile</button> <span id="ok2" class="muted"></span></p>` : ""}<div class="err" id="e2"></div></form></div>
  ${own ? `<div class="card"><h2>Camera box connection</h2>
    <p class="muted small">Run this on the mini-PC at the restaurant (it reads the cameras and sends only text events here):</p>
    <p><code class="k">python edge/edge.py --api ${esc(location.origin)} --key ${esc(loc.edge_key)}</code></p>
    <p class="small">Last contact: <b>${ago(loc.edge_last_seen)}</b></p>
    <p><button id="rot" class="small">Generate a new key</button> <button id="wipe" class="small danger">Reset all data for this location</button></p></div>` : ""}`);
  const bind = (id, okId, errId) => $(id).onsubmit = async e => {
    e.preventDefault();
    const d = {}; new FormData(e.target).forEach((v, k) => d[k] = (e.target[k].type === "number" ? Number(v) : v));
    e.target.querySelectorAll("input[type=checkbox]").forEach(c => d[c.name] = c.checked);  // unchecked boxes aren't in FormData
    try { await api(`/locations/${S.loc}`, "PATCH", d); $(okId).textContent = "Saved ✓"; $(errId).textContent = ""; S.locs = await api("/locations"); }
    catch (x) { $(errId).textContent = x.message; $(okId).textContent = ""; }
  };
  bind("#rules", "#ok1", "#e1"); bind("#prof", "#ok2", "#e2");
  if (own) posCard();
  if (own) {
    $("#rot").onclick = async () => { if (confirm("The camera box stops working until you use the new key. Continue?")) { await api(`/locations/${S.loc}/rotate-edge-key`, "POST"); S.locs = await api("/locations"); viewSettings(); } };
    $("#wipe").onclick = async () => { if (confirm("Delete all history and set every table to free?")) { await api(`/locations/${S.loc}/reset-data`, "POST"); toast("Data reset."); } };
  }
}

// ------------------------------------------------------------------ team
async function viewTeam() {
  shell("team", `<div class="card"><h2>Waiters &amp; cleaners — ${esc(curLoc()?.name || "")}</h2>
    <p class="muted small">Give each waiter their <b>sections</b> and alerts for those tables go only to them (if nobody on shift covers a section, everyone on shift is alerted). Staff don't need an account. Give each person their personal link: they open it on their phone, tap
    "Enable alerts", and get the "check in with your guests" notifications. They can also tap Served / Cleaned there.</p>
    <div id="staff"></div>
    <form id="sf" class="row" style="margin-top:12px"><div><label>Name</label><input name="name" required></div><div class="fit"><button class="primary">Add person</button></div></form></div>
    ${isOwner() ? `<div class="card"><h2>Managers</h2><div id="mgrs"></div>
    <h3 style="margin-top:18px">Invite a manager</h3><form id="mf"><div class="row">
      <div><label>Name</label><input name="name"></div><div><label>Email</label><input name="email" type="email" required></div>
      <div><label>Temporary password (8+)</label><input name="password" minlength="8" required></div></div>
      <label>Locations they can manage</label><div id="mlocs"></div>
      <p><button class="primary">Create manager</button></p><div class="err" id="me"></div></form></div>` : ""}`);
  const draw = async () => {
    const staff = await api(`/locations/${S.loc}/staff`);
    const areas = await api(`/locations/${S.loc}/areas`);
    $("#staff").innerHTML = staff.length ? `<table class="list">${staff.map(s => {
      const link = `${location.origin}/join.html?t=${s.token}`;
      return `<tr><td><b>${esc(s.name)}</b> ${s.push ? `<span class="pill ok">alerts on</span>` : ""}
          <div><label class="chk small"><input type="checkbox" data-shift="${s.id}" ${s.on_shift ? "checked" : ""}> on shift</label></div></td>
        <td class="small"><div class="muted">Sections (empty = everything):</div>${areas.map(a => `<label class="chk small"><input type="checkbox" data-area="${s.id}" value="${esc(a)}" ${s.areas.includes(a) ? "checked" : ""}> ${esc(a)}</label>`).join("") || `<span class="muted">Add tables with a "place" first</span>`}
          <div><code class="k">${esc(link)}</code></div></td>
        <td style="text-align:right;white-space:nowrap"><button class="small" data-cp="${esc(link)}">Copy link</button> <button class="small danger" data-ds="${s.id}">Remove</button></td></tr>`; }).join("")}</table>` : `<p class="muted">Nobody yet.</p>`;
    document.querySelectorAll("[data-shift]").forEach(c => c.onchange = async () => { try { await api(`/staff/${c.dataset.shift}`, "PATCH", { on_shift: c.checked }); } catch (e) { toast(e.message); } });
    document.querySelectorAll("[data-area]").forEach(c => c.onchange = async () => {
      const id = c.dataset.area, ch = [...document.querySelectorAll(`[data-area="${id}"]:checked`)].map(i => i.value);
      try { await api(`/staff/${id}`, "PATCH", { areas: ch }); toast("Sections saved", 1500); } catch (e) { toast(e.message); }
    });
    document.querySelectorAll("[data-cp]").forEach(b => b.onclick = () => { navigator.clipboard?.writeText(b.dataset.cp); toast("Link copied", 2000); });
    document.querySelectorAll("[data-ds]").forEach(b => b.onclick = async () => { await api(`/staff/${b.dataset.ds}`, "DELETE"); draw(); });
  };
  $("#sf").onsubmit = async e => { e.preventDefault(); await api(`/locations/${S.loc}/staff`, "POST", Object.fromEntries(new FormData(e.target))); e.target.reset(); draw(); };
  draw();
  if (isOwner()) {
    $("#mlocs").innerHTML = S.locs.map(l => `<label class="chk"><input type="checkbox" value="${l.id}" ${l.id === S.loc ? "checked" : ""}> ${esc(l.name)}</label>`).join("");
    const drawM = async () => {
      const users = (await api("/users")).filter(u => u.role === "manager");
      $("#mgrs").innerHTML = users.length ? `<table class="list">${users.map(u => `<tr><td><b>${esc(u.name || u.email)}</b><div class="muted small">${esc(u.email)}</div></td>
        <td class="small">${u.location_ids.map(i => esc(S.locs.find(l => l.id === i)?.name || i)).join(", ") || "<span class='muted'>no locations</span>"}</td>
        <td style="text-align:right"><button class="small danger" data-dm="${u.id}">Remove</button></td></tr>`).join("")}</table>` : `<p class="muted">No managers yet.</p>`;
      document.querySelectorAll("[data-dm]").forEach(b => b.onclick = async () => { if (confirm("Remove this manager?")) { await api(`/users/${b.dataset.dm}`, "DELETE"); drawM(); } });
    };
    $("#mf").onsubmit = async e => {
      e.preventDefault();
      const d = Object.fromEntries(new FormData(e.target));
      d.location_ids = [...document.querySelectorAll("#mlocs input:checked")].map(i => +i.value);
      try { await api("/users", "POST", d); e.target.reset(); $("#me").textContent = ""; drawM(); } catch (x) { $("#me").textContent = x.message; }
    };
    drawM();
  }
}

// ------------------------------------------------------------------ reports
async function viewReports() {
  const today = new Date().toLocaleDateString("en-CA");
  shell("reports", `<div class="row"><div class="fit"><label>Day</label><input type="date" id="day" value="${S.day || today}" max="${today}"></div></div><div id="rep"></div>`);
  const load = async () => {
    S.day = $("#day").value;
    const r = await api(`/locations/${S.loc}/report?day=${S.day}`);
    const v = x => x == null ? "—" : x;
    const W = 720, H = 220, pad = 28, n = r.hours.length, bw = (W - pad * 2) / n;
    const bars = r.hours.map((h, i) => {
      const x = pad + i * bw + 3, p = h.occupancy_pct ?? 0, bh = (H - 50) * p / 100;
      const col = h.future ? "var(--line)" : p >= 70 ? "var(--busy)" : p <= 25 ? "var(--mute)" : "var(--accent)";
      return `<rect x="${x}" y="${H - 28 - bh}" width="${bw - 6}" height="${Math.max(bh, h.future ? 0 : 1)}" rx="3" fill="${col}" opacity="${h.future ? .4 : 1}"><title>${h.label}: ${h.future ? "not yet" : p + "% of tables occupied, " + h.sessions + " parties seated"}</title></rect>
        ${h.future ? "" : `<text x="${x + (bw - 6) / 2}" y="${H - 32 - bh}" font-size="10" text-anchor="middle" fill="var(--mute)">${p}</text>`}
        <text x="${x + (bw - 6) / 2}" y="${H - 10}" font-size="10" text-anchor="middle" fill="var(--mute)">${h.hour}</text>`;
    }).join("");
    $("#rep").innerHTML = `
      <div class="stats">
        <div class="stat"><b>${r.parties}</b><span>parties seated</span></div>
        <div class="stat"><b>${r.table_turns}</b><span>turns per table</span></div>
        <div class="stat"><b>${v(r.avg_dwell_min)}${r.avg_dwell_min != null ? "<small> min</small>" : ""}</b><span>average stay</span></div>
        <div class="stat"><b>${v(r.avg_time_to_served_min)}${r.avg_time_to_served_min != null ? "<small> min</small>" : ""}</b><span>avg time to first service</span></div>
        <div class="stat"><b>${r.wait_alerts}</b><span>waiter alerts fired</span></div>
        <div class="stat"><b>${r.peak ? r.peak.label : "—"}</b><span>peak hour${r.peak ? " (" + r.peak.occupancy_pct + "%)" : ""}</span></div>
      </div>
      <div class="card"><h2>Busy hours — % of tables occupied, by hour</h2>
        <svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Occupancy by hour">${bars}
          <line x1="${pad}" x2="${W - pad}" y1="${H - 28}" y2="${H - 28}" stroke="var(--line)"/></svg>
        <p class="small"><span class="pill seated">Busy ≥ 70%</span> <span class="pill">Quiet ≤ 25%</span></p>
        <p><b>Full:</b> ${r.busy_hours.join(", ") || "<span class='muted'>no hour reached 70%</span>"}<br>
           <b>Empty:</b> ${r.quiet_hours.join(", ") || "<span class='muted'>none</span>"}</p>
        <p class="muted small">Open ${String(r.open_hour).padStart(2, "0")}:00–${String(r.close_hour).padStart(2, "0")}:00 · ${r.tables} tables${isOwner() ? "" : " · view only"}</p></div>`;
  };
  $("#day").onchange = load; await load();
}

// ------------------------------------------------------------------ owner overview
async function viewOverview() {
  if (!isOwner()) { location.hash = "#/floor"; return; }
  shell("overview", `<div id="ov"><p class="muted">Loading…</p></div>
    <div class="card"><h2>Add a location</h2><form id="lf"><div class="row">
      <div><label>Name</label><input name="name" required></div><div><label>Address</label><input name="address"></div>
      <div><label>Timezone</label><input name="tz" value="${esc(curLoc()?.tz || "UTC")}"></div></div>
      <div class="row"><div><label>Opens (hour)</label><input name="open_hour" type="number" value="9" min="0" max="23"></div>
      <div><label>Closes (hour)</label><input name="close_hour" type="number" value="23" min="1" max="24"></div>
      <div class="fit"><button class="primary">Add location</button></div></div><div class="err" id="le"></div></form></div>`);
  const rows = await api("/org/overview");
  const best = (k, hi = true) => { const v = rows.map(r => r[k]).filter(x => x != null); return v.length > 1 ? (hi ? Math.max(...v) : Math.min(...v)) : null; };
  const bp = best("parties");
  $("#ov").innerHTML = `<div class="card"><h2>Today across all locations</h2><table class="list">
    <tr><th>Location</th><th>Tables now</th><th>Queue</th><th>Parties</th><th>Avg stay</th><th>Time to service</th><th>Peak</th><th>Box</th></tr>
    ${rows.map(r => `<tr><td><a href="#/floor" data-go="${r.id}"><b>${esc(r.name)}</b></a></td>
      <td>${r.counts.occupied}/${r.counts.total} occupied${r.counts.dirty ? `, ${r.counts.dirty} dirty` : ""}</td><td>${r.queue}</td>
      <td>${r.parties}${bp != null && r.parties === bp ? " ★" : ""}</td><td>${r.avg_dwell_min ?? "—"}${r.avg_dwell_min != null ? " min" : ""}</td>
      <td>${r.avg_time_to_served_min ?? "—"}${r.avg_time_to_served_min != null ? " min" : ""}</td><td>${r.peak ? r.peak.label : "—"}</td>
      <td>${r.edge_last_seen && Date.now() - Date.parse(r.edge_last_seen) < 60000 ? `<span class="pill ok">online</span>` : `<span class="pill failed">offline</span>`}</td></tr>`).join("")}</table></div>`;
  document.querySelectorAll("[data-go]").forEach(a => a.onclick = () => { S.loc = +a.dataset.go; store.set("tw_loc", S.loc); });
  $("#lf").onsubmit = async e => {
    e.preventDefault();
    const d = Object.fromEntries(new FormData(e.target)); d.open_hour = +d.open_hour; d.close_hour = +d.close_hour;
    try { const l = await api("/locations", "POST", d); S.locs = await api("/locations"); S.loc = l.id; store.set("tw_loc", l.id); toast(`${l.name} added. Set up its cameras next.`); location.hash = "#/setup"; }
    catch (x) { $("#le").textContent = x.message; }
  };
}

// ------------------------------------------------------------------ router
async function render() {
  clearTimers(); window.onresize = null;
  const route = (location.hash.replace("#/", "") || "floor").split("?")[0];
  if (route === "verify") return viewVerify();
  if (route === "reset") return viewAuth("reset");
  if (route === "forgot") return viewAuth("forgot");
  if (!S.token) return viewAuth(route === "register" ? "register" : "login");
  if (!S.me) return boot();
  if (!S.locs.length) { $("#app").innerHTML = `<div class="wrap"><div class="card">No location assigned to your account. Ask the owner to give you access.<p><button id="lo">Sign out</button></p></div></div>`; $("#lo").onclick = logout; return; }
  if (route !== "floor") closeWs();
  const views = { floor: viewFloor, reports: viewReports, setup: viewSetup, settings: viewSettings, team: viewTeam, overview: viewOverview,
    login: viewFloor, register: viewFloor, ...VIEWS };
  try { await (views[route] || viewFloor)(); } catch (e) { if (S.token) toast(e.message); }
}
async function boot() {
  try {
    S.me = await api("/auth/me"); S.locs = await api("/locations");
    const saved = +store.get("tw_loc");
    S.loc = S.locs.find(l => l.id === saved)?.id ?? S.locs[0]?.id;
  } catch (_) { return; }
  render();
}
window.addEventListener("hashchange", render);
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
// startup happens at the end of views2.js (it adds more screens to VIEWS first)
