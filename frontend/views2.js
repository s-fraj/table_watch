"use strict";
/* Screens added for launch: activity log, account security, POS, camera discovery, floor-map editor. */

// ------------------------------------------------------------------ activity (audit log + corrections)
const ACTION_LABEL = {
  "table.correction": "Marked a status as wrong", "table.force": "Changed a table by hand", "table.update": "Edited a table",
  "table.delete": "Deleted a table", "table.create": "Added a table", "camera.add": "Added a camera", "camera.delete": "Deleted a camera",
  "location.update": "Changed settings", "layout.update": "Rearranged the floor map", "staff.update": "Changed a waiter",
  "staff.shift": "Shift on/off", "pos.rotate_credentials": "New POS secret", "auth.login": "Signed in", "auth.login_failed": "Failed sign-in",
  "auth.locked": "Account locked (too many tries)", "auth.password_changed": "Password changed", "auth.2fa_enabled": "Two-factor turned on",
  "auth.2fa_disabled": "Two-factor turned off", "auth.logout_all": "Signed out everywhere", "auth.register": "Account created",
};
VIEWS.activity = async function viewActivity() {
  shell("activity", `<div class="card"><h2>Who changed what</h2>
      <div class="row"><div><label>Show</label><select id="af"><option value="">Everything at this location</option><option value="table">Table changes &amp; corrections</option>
        <option value="auth">Sign-ins &amp; security</option><option value="location">Settings</option><option value="pos">POS</option></select></div></div>
      <div id="alist"></div><p><button id="amore" class="small" hidden>Show older</button></p></div>
    <div class="card"><h2>"This was wrong" corrections</h2>
      <p class="muted small">Every time someone taps <b>Wrong?</b> on a table, the camera box saves a picture. These pictures are the material for tuning detection.</p>
      <div id="clist"></div></div>`);
  let rows = [];
  const draw = () => {
    $("#alist").innerHTML = rows.length ? `<table class="list">${rows.map(r => `<tr><td class="small muted" style="white-space:nowrap">${new Date(r.ts).toLocaleString()}</td>
      <td><b>${esc(r.actor)}</b> — ${esc(ACTION_LABEL[r.action] || r.action)}${r.entity ? ` <span class="muted small">(${esc(r.entity)})</span>` : ""}
      ${r.detail && Object.keys(r.detail).length ? `<div class="muted small">${esc(JSON.stringify(r.detail))}</div>` : ""}</td></tr>`).join("")}</table>` : `<p class="muted">Nothing yet.</p>`;
  };
  const load = async more => {
    const q = new URLSearchParams({ location_id: S.loc, limit: 50 });
    if ($("#af").value) q.set("action", $("#af").value);
    if (more && rows.length) q.set("before_id", rows[rows.length - 1].id);
    const got = await api("/audit?" + q);
    rows = more ? rows.concat(got) : got; draw(); $("#amore").hidden = got.length < 50;
  };
  $("#af").onchange = () => load(); $("#amore").onclick = () => load(true); await load();
  const cs = await api(`/locations/${S.loc}/corrections`);
  $("#clist").innerHTML = cs.length ? `<table class="list"><tr><th>When</th><th>Table</th><th>System said</th><th>Truth</th><th>By</th><th></th></tr>${cs.map(c => `
    <tr><td class="small muted">${new Date(c.ts).toLocaleString()}</td><td><b>${esc(c.table)}</b></td><td>${STATE_LABEL[c.system_state] || c.system_state}</td>
    <td>${STATE_LABEL[c.true_state] || c.true_state}</td><td class="small">${esc(c.by)}</td>
    <td>${c.has_frame ? `<button class="small" data-fr="${c.id}">Picture</button>` : `<span class="muted small">no picture</span>`}</td></tr>`).join("")}</table>` : `<p class="muted">No corrections yet.</p>`;
  document.querySelectorAll("[data-fr]").forEach(b => b.onclick = async () => {
    const r = await fetch(`/api/corrections/${b.dataset.fr}/frame`, { headers: { Authorization: "Bearer " + S.token } });
    if (!r.ok) return toast("No picture available");
    const ov = document.createElement("div"); ov.className = "modal";
    ov.innerHTML = `<div class="card"><img src="${URL.createObjectURL(await r.blob())}" style="max-width:100%;border-radius:10px" alt="camera frame"><p><button class="small" id="cx">Close</button></p></div>`;
    document.body.appendChild(ov); ov.onclick = e => { if (e.target === ov) ov.remove(); }; $("#cx", ov).onclick = () => ov.remove();
  });
};

// ------------------------------------------------------------------ my account / security
VIEWS.security = async function viewSecurity() {
  S.me = await api("/auth/me");
  const m = S.me;
  shell("security", `
  <div class="card"><h2>Your account</h2><p>${esc(m.name || "")} <span class="muted">${esc(m.email)}</span> · <b>${m.role}</b> ·
    ${m.email_verified ? `<span class="pill ok">e-mail confirmed</span>` : `<span class="pill failed">e-mail not confirmed</span>`}</p></div>
  <div class="card"><h2>Two-factor sign-in</h2>
    ${m.totp_enabled ? `<p><span class="pill ok">On</span> Signing in needs a code from your authenticator app.</p>
      <form id="f2off"><div class="row"><div><label>Password</label><input name="password" type="password" required autocomplete="current-password"></div>
      <div><label>Code (or recovery code)</label><input name="code" required></div><div class="fit"><button class="danger">Turn off</button></div></div><div class="err" id="e2off"></div></form>`
    : `<p class="muted small">${m.role === "owner" ? "Strongly recommended for owners. " : ""}Use an authenticator app (Google Authenticator, Microsoft Authenticator, Aegis, 1Password…).</p>
      <div id="tfa"><button class="primary" id="tfastart">Set up two-factor</button></div>`}</div>
  <div class="card"><h2>Change password</h2><form id="fpw"><div class="row">
    <div><label>Current password</label><input name="current" type="password" required autocomplete="current-password"></div>
    <div><label>New password (8+)</label><input name="new" type="password" required minlength="8" autocomplete="new-password"></div>
    <div class="fit"><button class="primary">Change</button></div></div><div class="err" id="epw"></div><div class="ok" id="okpw"></div></form>
    <p class="muted small">Changing the password signs you out on every other device.</p>
    <p><button id="lo-all" class="small">Sign out on all devices</button></p></div>`);
  $("#fpw").onsubmit = async e => {
    e.preventDefault();
    try { const r = await api("/auth/password", "POST", Object.fromEntries(new FormData(e.target)));
      S.token = r.token; store.set("tw_token", r.token); e.target.reset(); $("#epw").textContent = ""; $("#okpw").textContent = "Password changed ✓"; }
    catch (x) { $("#epw").textContent = x.message; $("#okpw").textContent = ""; }
  };
  $("#lo-all").onclick = async () => { if (confirm("Sign out everywhere, including this device?")) { await api("/auth/logout-all", "POST"); logout(); } };
  if (m.totp_enabled) {
    $("#f2off").onsubmit = async e => {
      e.preventDefault();
      try { await api("/auth/2fa/disable", "POST", Object.fromEntries(new FormData(e.target))); toast("Two-factor turned off"); S.me = null; await boot(); location.hash = "#/security"; }
      catch (x) { $("#e2off").textContent = x.message; }
    };
  } else $("#tfastart").onclick = async () => {
    const r = await api("/auth/2fa/setup", "POST");
    $("#tfa").innerHTML = `<p><b>1.</b> Scan this picture with your authenticator app (or type the key by hand).</p>
      <div class="qr">${r.qr_svg}</div><p class="small">Key: <code class="k">${esc(r.secret)}</code></p>
      <p><b>2.</b> Type the 6-digit code it shows:</p>
      <form id="f2on" class="row"><div><input name="code" required inputmode="numeric" autocomplete="one-time-code"></div><div class="fit"><button class="primary">Turn on</button></div></form><div class="err" id="e2on"></div>`;
    $("#f2on").onsubmit = async e => {
      e.preventDefault();
      try {
        const x = await api("/auth/2fa/enable", "POST", { code: new FormData(e.target).get("code") });
        const codes = x.recovery_codes || [];
        $("#tfa").innerHTML = `<p><span class="pill ok">Two-factor is on</span></p><p><b>Save these recovery codes now.</b> Each works once if you lose your phone. They won't be shown again.</p>
          <pre class="codes">${codes.map(esc).join("\n")}</pre><p><button class="small" id="cpc">Copy</button> <button class="small primary" id="dn">I saved them</button></p>`;
        $("#cpc").onclick = () => { navigator.clipboard?.writeText(codes.join("\n")); toast("Copied", 1500); };
        $("#dn").onclick = async () => { S.me = null; await boot(); location.hash = "#/security"; };
      } catch (y) { $("#e2on").textContent = y.message; }
    };
  };
};

// ------------------------------------------------------------------ POS card (inside Settings)
async function posCard() {
  const el = $("#poscard"); if (!el) return;
  let p; try { p = await api(`/locations/${S.loc}/pos`); } catch (e) { el.innerHTML = `<h2>Cash register (POS) connection</h2><p class="err">${esc(e.message)}</p>`; return; }
  el.innerHTML = `<h2>Cash register (POS) connection</h2>
    <p class="muted small">The most reliable "served" signal: let your register tell TableWatch. Ask your POS vendor (or a developer) to send an HTTPS POST for each event. Set each table's <b>POS table no.</b> under Cameras &amp; tables.</p>
    <label>Webhook address</label><p><code class="k">${esc(p.url)}</code></p>
    <label>Secret (used to sign requests)</label><p><code class="k" id="possec" data-s="${esc(p.secret)}">••••••••••••••••</code> <button class="small" id="posshow">Show</button> <button class="small" id="poscopy">Copy</button></p>
    <details><summary class="small">How to send events</summary>
      <pre class="codes">POST ${esc(p.url)}
X-Signature: sha256=&lt;HMAC-SHA256 of the raw body, key = secret, hex&gt;
{"event": "served", "table": "12"}      // or {"events":[{...},{...}]}

events: served | cleaned | seated (table opened)
        paid, order_sent … (recorded only)</pre></details>
    <p><button class="small danger" id="posrot">Create a new secret</button></p>`;
  $("#posshow").onclick = () => { const c = $("#possec"); c.textContent = c.textContent.startsWith("•") ? c.dataset.s : "••••••••••••••••"; };
  $("#poscopy").onclick = () => { navigator.clipboard?.writeText($("#possec").dataset.s); toast("Secret copied", 1500); };
  $("#posrot").onclick = async () => { if (confirm("The register stops working until it uses the new secret. Continue?")) { await api(`/locations/${S.loc}/pos/rotate`, "POST"); posCard(); } };
}

// ------------------------------------------------------------------ camera discovery (inside Setup)
async function discoveryUI() {
  const box = $("#disc"); if (!box) return;
  const poll = async id => { for (let i = 0; i < 40; i++) { const j = await api(`/discovery/${id}`); if (j.status !== "pending" && j.status !== "running") return j; await new Promise(r => setTimeout(r, 1500)); } throw new Error("The camera box did not answer. Is it running and online?"); };
  const start = () => { box.innerHTML = `<button class="primary" id="dscan">Find cameras</button>`; $("#dscan").onclick = scan; };
  const scan = async () => {
    box.innerHTML = `<p class="muted">Scanning the restaurant network… (up to a minute)</p>`;
    try {
      const { id } = await api(`/locations/${S.loc}/discovery/scan`, "POST"); const j = await poll(id);
      if (j.status !== "done") throw new Error("Scan failed");
      const ds = j.result?.devices || [];
      box.innerHTML = ds.length ? `<table class="list">${ds.map((d, i) => `<tr><td><b>${esc(d.name || d.ip)}</b> <span class="muted small">${esc(d.ip)} ${esc(d.hardware || "")}</span></td>
        <td style="text-align:right"><button class="small" data-i="${i}">Use this camera</button></td></tr>`).join("")}</table><p><button class="small" id="dagain">Scan again</button></p>`
        : `<p class="muted">No ONVIF cameras answered. Check that cameras and the box are on the same network and ONVIF is enabled in the camera, or add the address by hand below.</p><p><button class="small" id="dagain">Scan again</button></p>`;
      $("#dagain").onclick = scan;
      box.querySelectorAll("[data-i]").forEach(b => b.onclick = () => creds(ds[+b.dataset.i]));
    } catch (e) { box.innerHTML = `<p class="err">${esc(e.message)}</p><p><button class="small" id="dagain">Try again</button></p>`; $("#dagain").onclick = scan; }
  };
  const creds = d => {
    box.innerHTML = `<p>Camera at <b>${esc(d.ip)}</b>. Enter the username and password you set on the camera:</p>
      <form id="dcf" class="row"><div><label>Name</label><input name="name" value="${esc(d.name || "Camera")}" required></div>
      <div><label>Username</label><input name="username" autocomplete="off" required></div>
      <div><label>Password</label><input name="password" type="password" autocomplete="off"></div>
      <div class="fit"><button class="primary">Look up video address</button></div></form><div class="err" id="derr"></div><p class="muted small">The password goes to your camera box only and is never shown here again.</p>`;
    $("#dcf").onsubmit = async e => {
      e.preventDefault(); const f = Object.fromEntries(new FormData(e.target));
      $("#derr").textContent = ""; box.querySelector("button.primary").disabled = true;
      try {
        const { id } = await api(`/locations/${S.loc}/discovery/resolve`, "POST", { ip: d.ip, xaddr: d.xaddr, username: f.username, password: f.password });
        const j = await poll(id);
        const st = j.result?.streams || [];
        if (j.status !== "done" || !st.length) throw new Error("No video stream found. Check the username and password.");
        box.innerHTML = `<p>${j.result.guessed ? "The camera did not describe itself, so these are common addresses that answered:" : "Pick a video stream (the higher the resolution, the more the box has to work):"}</p>
          <table class="list">${st.map((s, i) => `<tr><td><b>${esc(s.name)}</b> <span class="muted small">${s.width ? s.width + "×" + s.height : ""} ${esc(s.uri)}</span></td>
          <td style="text-align:right"><button class="small primary" data-u="${i}">Add this</button></td></tr>`).join("")}</table>`;
        box.querySelectorAll("[data-u]").forEach(b => b.onclick = async () => {
          try { await api(`/discovery/${id}/use`, "POST", { index: +b.dataset.u, name: f.name }); toast("Camera added. Testing it now…"); start(); await loadCams(); } catch (x) { toast(x.message); }
        });
      } catch (x) { $("#derr").textContent = x.message; box.querySelector("button.primary").disabled = false; }
    };
  };
  start();
}

// ------------------------------------------------------------------ floor-map editor (inside Setup)
async function layoutEditor() {
  const box = $("#layoutbox"); if (!box) return;
  const tables = (Z.tables || []).filter(t => t.kind === "table");
  if (!tables.length) { box.innerHTML = `<p class="muted">Add table zones first.</p>`; return; }
  const floor = await api(`/locations/${S.loc}/floor`);
  const items = floor.tables.map(t => ({ id: t.id, name: t.name, x: t.x, y: t.y, w: t.w, h: t.h, shape: t.shape || "rect" }));
  items.forEach((t, i) => { if (t.x == null) Object.assign(t, gridPos(items.length, i), { fresh: true }); });
  let sel = items[0].id;
  const draw = () => {
    box.innerHTML = `<div class="fmap edit" id="fm" style="aspect-ratio:16/9">${items.map(t => `<div class="tbl free onmap${t.shape === "round" ? " round" : ""}${t.id === sel ? " sel" : ""}" data-id="${t.id}"
        style="left:${t.x * 100}%;top:${t.y * 100}%;width:${t.w * 100}%;height:${t.h * 100}%"><div class="nm"><span>${esc(t.name)}</span></div></div>`).join("")}</div>
      <div class="row" style="margin-top:10px" id="lctl"></div>
      <p><button class="primary" id="lsave">Save map</button> <span class="muted small" id="lmsg">${items.some(t => t.fresh) ? "Not saved yet" : ""}</span></p>`;
    ctl();
    const fm = $("#fm");
    fm.querySelectorAll(".tbl").forEach(el => el.onpointerdown = ev => {
      const t = items.find(i => i.id === +el.dataset.id); sel = t.id; ev.preventDefault();
      const r = fm.getBoundingClientRect(), ox = (ev.clientX - r.left) / r.width - t.x, oy = (ev.clientY - r.top) / r.height - t.y;
      fm.querySelectorAll(".sel").forEach(e => e.classList.remove("sel")); el.classList.add("sel"); ctl();
      el.setPointerCapture(ev.pointerId);
      el.onpointermove = m => {
        t.x = Math.min(1 - t.w, Math.max(0, (m.clientX - r.left) / r.width - ox)); t.y = Math.min(1 - t.h, Math.max(0, (m.clientY - r.top) / r.height - oy));
        t.fresh = true; el.style.left = t.x * 100 + "%"; el.style.top = t.y * 100 + "%"; $("#lmsg").textContent = "Not saved yet";
      };
      el.onpointerup = () => { el.onpointermove = null; el.onpointerup = null; };
    });
    $("#lsave").onclick = async () => {
      try { await api(`/locations/${S.loc}/layout`, "PUT", items.map(({ id, x, y, w, h, shape }) => ({ id, x, y, w, h, shape })));
        items.forEach(t => delete t.fresh); $("#lmsg").textContent = "Saved ✓"; } catch (e) { toast(e.message); }
    };
  };
  const ctl = () => {
    const t = items.find(i => i.id === sel); if (!t) return;
    $("#lctl").innerHTML = `<div class="fit"><b>${esc(t.name)}</b></div>
      <div><label>Width %</label><input type="number" min="4" max="60" value="${Math.round(t.w * 100)}" id="lw"></div>
      <div><label>Height %</label><input type="number" min="4" max="60" value="${Math.round(t.h * 100)}" id="lh"></div>
      <div><label>Shape</label><select id="ls"><option value="rect">Square / rectangle</option><option value="round" ${t.shape === "round" ? "selected" : ""}>Round</option></select></div>`;
    const apply = () => { t.w = Math.min(0.6, Math.max(0.04, +$("#lw").value / 100)); t.h = Math.min(0.6, Math.max(0.04, +$("#lh").value / 100)); t.shape = $("#ls").value;
      t.x = Math.min(t.x, 1 - t.w); t.y = Math.min(t.y, 1 - t.h); t.fresh = true; draw(); };
    ["lw", "lh", "ls"].forEach(i => $("#" + i).onchange = apply);
  };
  draw();
}

// ------------------------------------------------------------------ start
S.token ? boot() : render();
