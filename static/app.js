const $ = s => document.querySelector(s);
const canvas = $("#board"), ctx = canvas.getContext("2d");
let tool = "pen", drawing = false, points = [], objects = [], comments = [];

async function api(path, opts = {}) {
  const r = await fetch(path, {headers: {"Content-Type": "application/json"}, ...opts});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}
const pos = e => {
  const r = canvas.getBoundingClientRect();
  return {x: (e.clientX - r.left) * 2000 / r.width, y: (e.clientY - r.top) * 1200 / r.height};
};
function drawBoard() {
  ctx.clearRect(0, 0, 2000, 1200);
  ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, 2000, 1200);
  for (const o of objects) {
    const d = o.data;
    if (o.kind === "stroke") {
      ctx.strokeStyle = d.color; ctx.lineWidth = d.width; ctx.lineCap = "round"; ctx.lineJoin = "round";
      ctx.beginPath(); d.points.forEach(([x, y], i) => i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)); ctx.stroke();
    } else {
      ctx.fillStyle = d.color; ctx.font = `${d.size}px sans-serif`; ctx.fillText(d.text, d.x, d.y);
    }
  }
}
function renderPins() {
  const pins = $("#pins"); pins.innerHTML = "";
  comments.forEach(c => {
    const el = document.createElement("div");
    el.className = "pin"; el.textContent = "!"; el.title = c.text;
    el.style.left = (c.x / 20) + "%"; el.style.top = (c.y / 12) + "%";
    el.onclick = () => { if (confirm(`Comment #${c.id} (${c.author}):\n${c.text}\n\nRemove it?`)) removeComment(c.id); };
    pins.appendChild(el);
  });
  $("#comment-count").textContent = comments.length;
  $("#comment-list").innerHTML = comments.map(c =>
    `<li><b>#${c.id}</b> (${c.author}) at ${c.x|0},${c.y|0}: ${escapeHtml(c.text)}
     <button class="comment-del" data-id="${c.id}">✕</button></li>`).join("") || "<li class='muted'>No comments yet.</li>";
  document.querySelectorAll(".comment-del").forEach(b => b.onclick = () => removeComment(+b.dataset.id));
}
const escapeHtml = s => s.replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
async function removeComment(id) { await api(`/api/board/comments/${id}`, {method: "DELETE"}); await loadBoard(); }
async function loadBoard() {
  const j = await api("/api/board");
  objects = j.objects; comments = j.comments;
  drawBoard(); renderPins();
  $("#activity-list").innerHTML = j.activity.map(a => `<li>${escapeHtml(a.message)} <span class="muted small">${a.created_at}</span></li>`).join("") || "<li class='muted'>Nothing yet.</li>";
}
canvas.addEventListener("pointerdown", e => {
  if (tool === "erase") return; // handled on click
  const p = pos(e);
  if (tool === "text") {
    const text = prompt("Text to place on the board:");
    if (text) api("/api/board/objects", {method: "POST", body: JSON.stringify({kind: "text", data: {x: p.x, y: p.y, text, color: $("#color").value, size: 28}})}).then(loadBoard);
    return;
  }
  drawing = true; points = [[p.x, p.y]]; canvas.setPointerCapture(e.pointerId);
});
canvas.addEventListener("pointermove", e => {
  if (!drawing) return;
  const p = pos(e); points.push([p.x, p.y]);
  ctx.strokeStyle = $("#color").value; ctx.lineWidth = +$("#width").value; ctx.lineCap = "round";
  const a = points[points.length - 2], b = points[points.length - 1];
  ctx.beginPath(); ctx.moveTo(a[0], a[1]); ctx.lineTo(b[0], b[1]); ctx.stroke();
});
canvas.addEventListener("pointerup", async () => {
  if (!drawing) return; drawing = false;
  if (points.length >= 2) await api("/api/board/objects", {method: "POST", body: JSON.stringify({kind: "stroke", data: {points, color: $("#color").value, width: +$("#width").value}})}).catch(err => alert(err.message));
  await loadBoard();
});
canvas.addEventListener("click", async e => {
  if (tool !== "erase") return;
  const p = pos(e);
  // nearest object within 30px wins (text anchor / stroke point)
  let best = null, bestD = 30;
  for (const o of objects) {
    const d = o.data;
    const dists = o.kind === "text" ? [Math.hypot(d.x - p.x, d.y - p.y)]
      : d.points.map(([x, y]) => Math.hypot(x - p.x, y - p.y));
    const m = Math.min(...dists);
    if (m < bestD) { bestD = m; best = o; }
  }
  if (best) { await api(`/api/board/objects/${best.id}`, {method: "DELETE"}); await loadBoard(); }
});
document.querySelectorAll(".tool").forEach(b => b.onclick = () => {
  tool = b.dataset.tool;
  document.querySelectorAll(".tool").forEach(x => x.classList.toggle("active", x === b));
  document.querySelectorAll(".tool").forEach(x => x.classList.toggle("ghost", x !== b));
});
$("#undo-btn").onclick = async () => {
  const last = objects[objects.length - 1];
  if (last) { await api(`/api/board/objects/${last.id}`, {method: "DELETE"}); await loadBoard(); }
};
$("#reset-btn").onclick = async () => {
  if (!confirm("Reset the whole board? Every object and comment goes.")) return;
  await api("/api/board/reset", {method: "POST", body: JSON.stringify({confirm: true})});
  await loadBoard();
};
$("#mint-btn").onclick = async () => {
  const j = await api("/api/keys", {method: "POST", body: JSON.stringify({lifetime_hours: +$("#key-lifetime").value})});
  const el = $("#new-key"); el.hidden = false; el.textContent = j.key;
  await refreshKeys();
};
async function refreshKeys() {
  const j = await api("/api/keys");
  $("#key-list").innerHTML = j.keys.map(k =>
    `<li><code>${k.key_prefix}…</code> ${k.revoked_at ? "revoked" : "active"} ${k.expires_at ? "· expires " + new Date(k.expires_at * 1000).toLocaleString() : "· no expiry"}
     ${k.revoked_at ? "" : `<button class="comment-del" data-id="${k.id}">revoke</button>`}</li>`).join("") || "<li class='muted'>No keys yet.</li>";
  document.querySelectorAll("#key-list .comment-del").forEach(b => b.onclick = async () => { await api(`/api/keys/${b.dataset.id}`, {method: "DELETE"}); await refreshKeys(); });
}
async function refreshOAuth() {
  const j = await api("/api/oauth/authorizations");
  $("#oauth-list").innerHTML = j.authorizations.map(a =>
    `<li><code>${escapeHtml(a.client_name || a.client_id)}</code> ${a.active ? "active" : "revoked"} · ${escapeHtml(a.scope)}
     ${a.active ? `<button class="comment-del" data-id="${a.id}">revoke</button>` : ""}</li>`).join("") || "<li class='muted'>No apps connected yet.</li>";
  document.querySelectorAll("#oauth-list .comment-del").forEach(b => b.onclick = async () => { await api(`/api/oauth/authorizations/${b.dataset.id}`, {method: "DELETE"}); await refreshOAuth(); });
}
async function checkMe() {
  const j = await api("/api/me");
  if (j.user) {
    $("#login-card").hidden = true; $("#app").hidden = false;
    $("#user-email").textContent = j.user.email; $("#logout-btn").hidden = false;
    await loadBoard(); await refreshKeys(); await refreshOAuth();
  } else {
    $("#login-card").hidden = false; $("#app").hidden = true;
  }
}
$("#login-btn").onclick = async () => { try { await api("/api/login", {method: "POST", body: JSON.stringify({email: $("#email").value, password: $("#password").value})}); await checkMe(); } catch (e) { const el = $("#auth-error"); el.hidden = false; el.textContent = e.message; } };
$("#register-btn").onclick = async () => { try { await api("/api/register", {method: "POST", body: JSON.stringify({email: $("#email").value, password: $("#password").value})}); await checkMe(); } catch (e) { const el = $("#auth-error"); el.hidden = false; el.textContent = e.message; } };
$("#logout-btn").onclick = async () => { await api("/api/logout", {method: "POST"}); await checkMe(); };
checkMe();
