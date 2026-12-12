"use strict";
const token = new URLSearchParams(location.search).get("t");
const $ = s => document.querySelector(s);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
let data = null;
const mins = iso => Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 60000));

async function load() {
  const r = await fetch(`/api/join/${encodeURIComponent(token)}`);
  if (!r.ok) { $("#err").textContent = "This link is not valid. Ask your manager for a new one."; return false; }
  data = await r.json(); draw(); return true;
}
function draw() {
  $("#who").textContent = `${data.name} · ${data.location}`;
  $("#shift").checked = data.on_shift;
  $("#mysec").textContent = data.areas.length ? `Your sections: ${data.areas.join(", ")}` : "Your sections: all tables";
  $("#todo").innerHTML = data.todo.length ? data.todo.map(t => `
    <div class="row" style="align-items:center;border-bottom:1px solid var(--line);padding:8px 0">
      <div><b>${esc(t.name)}</b>${t.area ? ` <span class="muted">(${esc(t.area)})</span>` : ""}<br>
        <span class="pill ${t.state}">${t.state === "seated" ? "Seated " + mins(t.since) + " min" : "Needs cleaning"}</span></div>
      <div class="fit"><button class="primary" data-a="${t.state === "seated" ? "served" : "cleaned"}" data-id="${t.id}">${t.state === "seated" ? "Mark served" : "Mark cleaned"}</button></div>
    </div>`).join("") : `<p class="muted">All good — nothing needs attention.</p>`;
  $("#notes").innerHTML = data.notifications.length ? data.notifications.map(n =>
    `<li>${n.kind === "clean" ? "🧽" : "🔔"} ${esc(n.message)} <span class="muted small">· ${mins(n.ts)} min ago</span></li>`).join("") : `<li class="muted">No alerts yet.</li>`;
  document.querySelectorAll("[data-a]").forEach(b => b.onclick = async () => {
    b.disabled = true;
    await fetch(`/api/join/${encodeURIComponent(token)}/tables/${b.dataset.id}/${b.dataset.a}`, { method: "POST" });
    load();
  });
}

function beep() {
  try { navigator.vibrate?.([200, 100, 200]); const a = new (window.AudioContext || window.webkitAudioContext)(), o = a.createOscillator();
    o.connect(a.destination); o.frequency.value = 880; o.start(); setTimeout(() => { o.stop(); a.close(); }, 250); } catch (_) {}
}
function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/staff/${encodeURIComponent(token)}`);
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "notification") {
      beep();
      if (Notification.permission === "granted") new Notification("TableWatch", { body: m.data.message });
    }
    load();
  };
  ws.onclose = () => setTimeout(connect, 2000);
}

async function enablePush() {
  const msg = $("#pushmsg");
  try {
    const perm = await Notification.requestPermission();
    if (perm !== "granted") { msg.textContent = "Notifications are blocked. Allow them in your browser settings, or just keep this page open."; return; }
    const { key } = await (await fetch("/api/push/key")).json();
    if (!key || !("serviceWorker" in navigator) || !("PushManager" in window)) {
      msg.textContent = "Alerts will pop up while this page is open. (Background push isn't set up on this server yet.)"; $("#pushbtn").remove(); return;
    }
    const reg = await navigator.serviceWorker.register("/sw.js"); await navigator.serviceWorker.ready;
    const pad = "=".repeat((4 - key.length % 4) % 4), raw = atob((key + pad).replace(/-/g, "+").replace(/_/g, "/"));
    const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: Uint8Array.from(raw, c => c.charCodeAt(0)) });
    await fetch(`/api/join/${encodeURIComponent(token)}/push`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(sub.toJSON()) });
    msg.textContent = "Alerts are on for this phone ✓"; $("#pushbtn").remove();
  } catch (e) { msg.textContent = "Couldn't enable alerts: " + e.message; }
}
$("#pushbtn").onclick = enablePush;
$("#shift").onchange = async e => {
  const on = e.target.checked;
  const r = await fetch(`/api/join/${encodeURIComponent(token)}/shift`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ on_shift: on }) });
  if (!r.ok) e.target.checked = !on; else load();
};
if (!("Notification" in window)) $("#pushbtn").remove();
setInterval(() => data && draw(), 30000);
if (!token) $("#err").textContent = "Missing link."; else load().then(ok => ok && (connect(), data.push && $("#pushbtn")?.remove()));
