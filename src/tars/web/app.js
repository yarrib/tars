// tars PWA -- vanilla JS, hash-routed, no build step.

const $ = (s, el = document) => el.querySelector(s);
const view = $("#view");

// ---------------------------------------------------------------- utilities

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const safeUrl = (u) => /^https?:\/\//i.test(u || "") ? u : null;

function getToken() { try { return localStorage.getItem("tars.token") || ""; } catch { return ""; } }
function setToken(t) { try { localStorage.setItem("tars.token", t); } catch { /* private mode */ } }

async function api(path, opts = {}) {
  const headers = { "content-type": "application/json" };
  const tok = getToken();
  if (tok) headers.authorization = `Bearer ${tok}`;
  const res = await fetch(`/api${path}`, {
    ...opts, headers, body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) { $("#settings").showModal(); throw new Error("Needs access token"); }
  if (!res.ok) throw new Error((await res.text()) || res.statusText);
  return res.json();
}

// Start a run without waiting on it: on serverless hosting the run lives
// inside this request and can take minutes. The UI polls instead.
function startRun(threadId) {
  api(`/threads/${threadId}/run`, { method: "POST" }).catch(() => {}).finally(() => {
    if (location.hash === `#/t/${threadId}`) route();
  });
}

function toast(msg) {
  const t = document.createElement("div");
  t.className = "toast"; t.textContent = msg; t.setAttribute("role", "status");
  document.body.append(t); setTimeout(() => t.remove(), 2200);
}

function ago(iso) {
  if (!iso) return "";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  const fut = s < 0, a = Math.abs(s);
  const v = a < 60 ? "now" : a < 3600 ? `${Math.round(a / 60)}m` : a < 86400 ? `${Math.round(a / 3600)}h` : `${Math.round(a / 86400)}d`;
  return v === "now" ? v : fut ? `in ${v}` : `${v} ago`;
}

function money(p, c) {
  if (p == null) return "";
  try { return new Intl.NumberFormat(undefined, { style: "currency", currency: c || "USD" }).format(p); }
  catch { return `${p} ${c || ""}`; }
}

// Tiny markdown: headings, lists, checkboxes, bold, links. Escapes first.
function md(src) {
  const inline = (s) => esc(s)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  let out = "", inList = false;
  for (const raw of String(src || "").split("\n")) {
    const line = raw.trimEnd();
    const li = line.match(/^\s*[-*]\s+(\[( |x|X)\]\s+)?(.*)$/);
    if (li) {
      if (!inList) { out += "<ul>"; inList = true; }
      const done = li[2] && li[2].toLowerCase() === "x";
      const box = li[1] ? (done ? "☑ " : "☐ ") : "";
      out += `<li class="${done ? "done" : ""}">${box}${inline(li[3])}</li>`;
      continue;
    }
    if (inList) { out += "</ul>"; inList = false; }
    const h = line.match(/^(#{1,3})\s+(.*)$/);
    if (h) out += `<h3>${inline(h[2])}</h3>`;
    else if (line.trim()) out += `<p>${inline(line)}</p>`;
  }
  return out + (inList ? "</ul>" : "");
}

// ---------------------------------------------------------------- components

function findingCard(f, { showThread = false } = {}) {
  const url = safeUrl(f.url);
  const title = url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(f.title)}</a>` : esc(f.title);
  const fb = f.feedback ? `<span class="pill ${f.feedback === "up" || f.feedback === "bought" ? "good" : f.feedback === "down" ? "bad" : ""}">${esc(f.feedback)}</span>` : "";
  return `
  <article class="card ${f.must_act && !f.feedback ? "act" : ""}" data-finding="${esc(f.id)}">
    <div class="spread"><h3>${title}</h3>${fb}</div>
    <div class="meta">
      ${f.price != null ? `<span class="price">${esc(money(f.price, f.currency))}</span>` : ""}
      ${f.merchant ? `<span>${esc(f.merchant)}</span>` : ""}
      <span class="pill">${esc(f.kind)}</span>
      <span title="Predicted fit ${Math.round(f.score * 100)}%"><span class="fit"><i style="width:${Math.round(f.score * 100)}%"></i></span></span>
      ${f.expires_at ? `<span>ends ${esc(f.expires_at.slice(0, 10))}</span>` : ""}
      ${showThread && f.thread_title ? `<a href="#/t/${esc(f.thread_id)}">${esc(f.thread_title)}</a>` : ""}
      <span>${ago(f.created_at)}</span>
    </div>
    <div class="why">${md(f.why)}</div>
    ${f.tradeoffs ? `<details><summary>Trade-offs</summary>${md(f.tradeoffs)}</details>` : ""}
    <div class="row" style="margin-top:8px">
      <button class="chip ${f.feedback === "up" ? "on" : ""}" data-fb="up" aria-label="Good pick">👍</button>
      <button class="chip ${f.feedback === "down" ? "on" : ""}" data-fb="down" aria-label="Not for me">👎</button>
      <button class="chip ${f.feedback === "saved" ? "on" : ""}" data-fb="saved">Save</button>
      ${f.kind === "deal" || f.kind === "option" ? `<button class="chip ${f.feedback === "bought" ? "on" : ""}" data-fb="bought">Bought</button>` : ""}
      <button class="chip ${f.feedback === "dismissed" ? "on" : ""}" data-fb="dismissed">Dismiss</button>
    </div>
    <form class="fbnote row" hidden style="margin-top:8px">
      <input name="note" placeholder="What was off? (helps tars learn)" aria-label="Feedback note">
      <button class="ghost">Send</button>
    </form>
  </article>`;
}

// Feedback is the main teaching signal, so make it one tap, with an
// optional "why" right after a thumbs-down.
view.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-fb]");
  if (!b) return;
  const card = b.closest("[data-finding]");
  const id = card.dataset.finding;
  const val = b.classList.contains("on") ? null : b.dataset.fb;
  try {
    await api(`/findings/${id}/feedback`, { method: "POST", body: { feedback: val } });
    card.querySelectorAll("[data-fb]").forEach((x) => x.classList.toggle("on", x === b && val));
    const form = card.querySelector(".fbnote");
    if (val === "down" || val === "dismissed") { form.hidden = false; form.note.focus(); form.dataset.val = val; }
    else form.hidden = true;
    if (val) toast(val === "bought" ? "Noted — tars will learn from this" : "Noted");
  } catch (err) { toast(err.message); }
});
view.addEventListener("submit", async (e) => {
  const form = e.target.closest(".fbnote");
  if (!form) return;
  e.preventDefault();
  const id = form.closest("[data-finding]").dataset.finding;
  await api(`/findings/${id}/feedback`, { method: "POST", body: { feedback: form.dataset.val, note: form.note.value } });
  form.hidden = true; toast("Thanks — that helps");
});

function prefRow(p) {
  const pill = p.status === "proposed" ? `<span class="pill accent">guess · ${Math.round(p.confidence * 100)}%</span>`
    : p.status === "rejected" ? `<span class="pill bad">rejected</span>`
    : p.source === "stated" ? `<span class="pill">you said</span>`
    : `<span class="pill good">learned · ${Math.round(p.confidence * 100)}%</span>`;
  return `
  <div class="card" data-pref="${esc(p.id)}">
    <div class="spread"><div>${esc(p.statement)}</div>${pill}</div>
    ${p.evidence ? `<div class="muted small" style="margin-top:4px">${esc(p.evidence)}</div>` : ""}
    <div class="row" style="margin-top:8px">
      ${p.status !== "active" || p.source !== "stated" ? `<button class="chip" data-pact="confirm">${p.status === "proposed" ? "Yes, that's me" : "Confirm"}</button>` : ""}
      ${p.status !== "rejected" ? `<button class="chip" data-pact="reject">${p.status === "proposed" ? "No" : "Not true"}</button>` : ""}
      <button class="chip" data-pact="edit">Edit</button>
    </div>
  </div>`;
}

view.addEventListener("click", async (e) => {
  const b = e.target.closest("[data-pact]");
  if (!b) return;
  const row = b.closest("[data-pref]");
  const id = row.dataset.pref;
  const act = b.dataset.pact;
  if (act === "edit") {
    const cur = row.querySelector(".spread > div").textContent;
    const next = prompt("Say it the way you'd put it:", cur);
    if (!next || next === cur) return;
    await api(`/prefs/${id}`, { method: "PATCH", body: { statement: next } });
  } else {
    await api(`/prefs/${id}/${act}`, { method: "POST", body: {} });
  }
  route();
});

// ---------------------------------------------------------------- views

async function inboxView() {
  const d = await api("/inbox");
  const byThread = {};
  for (const f of d.fresh) (byThread[f.thread_id] ||= { title: f.thread_title, items: [] }).items.push(f);
  const groups = Object.entries(byThread);

  view.innerHTML = `
    <h1>Inbox</h1>
    ${d.must_act.length ? `
      <h2>Worth acting on</h2>
      <p class="muted small">Time-limited and a strong fit. Everything else below can wait.</p>
      ${d.must_act.map((f) => findingCard(f, { showThread: true })).join("")}` : ""}

    ${d.questions.length || d.proposals.length ? `<h2>tars is wondering</h2>` : ""}
    ${d.questions.map((q) => `
      <div class="card">
        <div class="muted small"><a href="#/t/${esc(q.thread_id)}">${esc(q.thread_title)}</a></div>
        <div style="margin:4px 0 8px">${esc(q.body)}</div>
        <form class="row" data-answer="${esc(q.thread_id)}">
          <input name="body" placeholder="Your answer" aria-label="Answer" required>
          <button>Reply</button>
        </form>
      </div>`).join("")}
    ${d.proposals.map(prefRow).join("")}

    <h2>New finds <span class="muted small">— browse whenever</span></h2>
    ${groups.length ? groups.map(([tid, g]) => `
      <div class="group-h"><h3>${esc(g.title)}</h3><a href="#/t/${esc(tid)}">open thread →</a></div>
      ${g.items.slice(0, 4).map((f) => findingCard(f)).join("")}
      ${g.items.length > 4 ? `<a class="muted small" href="#/t/${esc(tid)}">+${g.items.length - 4} more</a>` : ""}
    `).join("") : `<div class="empty">Nothing new. ${d.must_act.length ? "" : "tars is either working or waiting for its next wake-up."}<br><a href="#/threads">Start a thread →</a></div>`}
  `;
  view.querySelectorAll("[data-answer]").forEach((form) => form.addEventListener("submit", async (e) => {
    e.preventDefault();
    await api(`/threads/${form.dataset.answer}/messages`, { method: "POST", body: { body: form.body.value } });
    startRun(form.dataset.answer);
    toast("Got it — tars will pick it up"); route();
  }));
}

async function threadsView() {
  const list = await api("/threads");
  view.innerHTML = `
    <h1>Threads</h1>
    <form class="composer" id="compose">
      <textarea name="request" placeholder="What should tars work on?&#10;e.g. “Keep an eye out for good trail running shoe deals” or “Help me plan a built-in dining bench with storage”" aria-label="New thread request" required></textarea>
      <div class="row end"><span class="muted small" id="composeHint"></span><button>Start</button></div>
    </form>
    <h2>Your threads</h2>
    ${list.length ? list.map((t) => `
      <a class="card" href="#/t/${esc(t.id)}" style="display:block;text-decoration:none">
        <div class="spread"><h3>${esc(t.title)}</h3>
          <span class="pill ${t.status === "active" ? "good" : ""}">${esc(t.status)}</span></div>
        <div class="meta">
          <span>${t.kind === "watch" ? "Watching" : "Project"}</span>
          ${t.domain ? `<span>${esc(t.domain)}</span>` : ""}
          ${t.unreviewed ? `<span class="pill accent">${t.unreviewed} new</span>` : ""}
          ${t.next_run_at && t.status === "active" ? `<span>next look ${ago(t.next_run_at)}</span>` : ""}
        </div>
      </a>`).join("") : `<div class="empty">No threads yet.</div>`}
  `;
  $("#compose").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = e.target.querySelector("button");
    btn.disabled = true; $("#composeHint").textContent = "Figuring out what you mean…";
    try {
      const t = await api("/threads", { method: "POST", body: { request: e.target.request.value } });
      startRun(t.id);
      location.hash = `#/t/${t.id}`;
    } catch (err) { toast(err.message); btn.disabled = false; $("#composeHint").textContent = ""; }
  });
}

let threadTab = "finds";
let threadPoll;
async function threadView(id) {
  const d = await api(`/threads/${id}`);
  const t = d.thread;
  const cadence = t.cadence_hours ? `every ${t.cadence_hours < 24 ? `${t.cadence_hours}h` : `${+(t.cadence_hours / 24).toFixed(1)}d`}` : "on demand";
  const tabs = { finds: `Finds (${d.findings.length})`, plan: "Plan & notes", talk: "Conversation", runs: "Runs" };
  const live = d.findings.filter((f) => f.feedback !== "dismissed" && f.feedback !== "down");
  const hidden = d.findings.length - live.length;

  const body = {
    finds: () => live.length || hidden ? live.map((f) => findingCard(f)).join("") +
      (hidden ? `<details><summary>${hidden} dismissed or disliked</summary>${d.findings.filter((f) => !live.includes(f)).map((f) => findingCard(f)).join("")}</details>` : "")
      : `<div class="empty">${d.running ? "tars is researching right now…" : "No finds yet."}</div>`,
    plan: () => `
      <h2>Goal</h2><div class="md">${md(t.goal || "Not set yet.")}</div>
      <h2>Plan</h2><div class="md">${md(t.plan) || '<p class="muted">No plan yet.</p>'}</div>
      <h2>tars' working notes</h2><div class="md muted">${md(t.notes) || "<p>Empty until the first run.</p>"}</div>
      <h2>Taste in play</h2>${d.prefs.map(prefRow).join("") || '<p class="muted">Nothing learned yet.</p>'}`,
    talk: () => `
      ${d.messages.map((m) => `<div class="msg ${m.role} ${m.is_question ? "q" : ""}">${esc(m.body)}<div class="muted small">${m.role === "tars" ? "tars · " : ""}${ago(m.created_at)}</div></div>`).join("")}
      <form class="row" id="say" style="margin-top:12px">
        <input name="body" placeholder="Steer tars: “under $120”, “skip Amazon”, “bench is 72in wide”…" aria-label="Message" required>
        <button>Send</button>
      </form>`,
    runs: () => d.runs.map((r) => `
      <div class="card">
        <div class="spread"><span>${esc(r.trigger)} · ${ago(r.started_at)}</span>
          <span class="pill ${r.status === "ok" ? "good" : r.status === "error" ? "bad" : "accent"}">${esc(r.status)}</span></div>
        ${r.summary ? `<div class="md">${md(r.summary)}</div>` : ""}
        ${r.error ? `<div class="small" style="color:var(--bad)">${esc(r.error)}</div>` : ""}
        <div class="muted small">${r.input_tokens.toLocaleString()} in · ${r.output_tokens.toLocaleString()} out</div>
      </div>`).join("") || `<div class="empty">No runs yet.</div>`,
  };

  view.innerHTML = `
    <a href="#/threads" class="muted small">← Threads</a>
    <h1>${esc(t.title)}</h1>
    <div class="meta muted small row">
      <span class="pill ${t.status === "active" ? "good" : ""}">${esc(t.status)}</span>
      <span>${t.kind === "watch" ? "Watching" : "Project"} · ${esc(cadence)}</span>
      ${t.next_run_at && t.status === "active" ? `<span>next look ${ago(t.next_run_at)}</span>` : ""}
      ${d.running ? `<span class="pulse">researching</span>` : ""}
    </div>
    <p class="muted small" style="margin:6px 0">“${esc(t.brief)}”</p>
    <div class="row">
      <button id="runNow" ${d.running ? "disabled" : ""}>Look now</button>
      <button class="ghost" id="toggle">${t.status === "active" ? "Pause" : "Resume"}</button>
      ${t.kind === "watch" ? `<select id="cadence" aria-label="How often" style="width:auto">
        ${[6, 12, 24, 48, 168].map((h) => `<option value="${h}" ${t.cadence_hours === h ? "selected" : ""}>${h < 24 ? `every ${h}h` : h === 168 ? "weekly" : `every ${h / 24}d`}</option>`).join("")}
        ${[6, 12, 24, 48, 168].includes(t.cadence_hours) ? "" : `<option selected>${esc(cadence)}</option>`}
      </select>` : ""}
      <button class="ghost" id="del" aria-label="Delete thread">Delete</button>
    </div>
    <div class="seg" role="tablist">${Object.entries(tabs).map(([k, v]) => `<button role="tab" data-ttab="${k}" class="${k === threadTab ? "on" : ""}">${v}</button>`).join("")}</div>
    <section>${body[threadTab]()}</section>
  `;

  clearTimeout(threadPoll);
  const poll = () => {
    if (location.hash !== `#/t/${id}`) return;
    // Don't re-render under someone who is typing.
    if (view.contains(document.activeElement) && document.activeElement.matches("input, textarea")) threadPoll = setTimeout(poll, 8000);
    else threadView(id);
  };
  if (d.running) threadPoll = setTimeout(poll, 8000);

  view.querySelectorAll("[data-ttab]").forEach((b) => b.addEventListener("click", () => { threadTab = b.dataset.ttab; threadView(id); }));
  $("#runNow").addEventListener("click", () => { startRun(id); toast("tars is on it"); setTimeout(() => threadView(id), 1500); });
  $("#toggle").addEventListener("click", async () => { await api(`/threads/${id}`, { method: "PATCH", body: { status: t.status === "active" ? "paused" : "active" } }); threadView(id); });
  $("#del").addEventListener("click", async () => { if (confirm("Delete this thread and its finds?")) { await api(`/threads/${id}`, { method: "DELETE" }); location.hash = "#/threads"; } });
  $("#cadence")?.addEventListener("change", async (e) => { await api(`/threads/${id}`, { method: "PATCH", body: { cadence_hours: +e.target.value } }); toast("Cadence updated"); });
  $("#say")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    await api(`/threads/${id}/messages`, { method: "POST", body: { body: e.target.body.value } });
    startRun(id);
    toast("tars will take that into account"); threadView(id);
  });
}

async function tasteView() {
  const prefs = await api("/prefs");
  const proposed = prefs.filter((p) => p.status === "proposed");
  const rejected = prefs.filter((p) => p.status === "rejected");
  const active = prefs.filter((p) => p.status === "active");
  const byDomain = {};
  for (const p of active) (byDomain[p.domain] ||= []).push(p);
  view.innerHTML = `
    <h1>Taste</h1>
    <p class="muted">What tars believes you want. It learns from your reactions; you can correct it any time.</p>
    <form class="composer" id="addPref">
      <div class="row">
        <input name="statement" placeholder="Tell tars something: “I wear 10.5 wide”" aria-label="Preference" required style="flex:1 1 100%">
        <input name="domain" placeholder="area (optional)" aria-label="Area" style="flex:1;min-width:110px">
        <button>Add</button>
      </div>
    </form>
    ${proposed.length ? `<h2>Guesses to check</h2>${proposed.map(prefRow).join("")}` : ""}
    ${Object.keys(byDomain).sort().map((dom) => `<h2>${dom === "*" ? "Everywhere" : esc(dom)}</h2>${byDomain[dom].map(prefRow).join("")}`).join("")}
    ${!active.length && !proposed.length ? `<div class="empty">Nothing yet. Start a thread and react to a few finds.</div>` : ""}
    ${rejected.length ? `<details style="margin-top:20px"><summary>${rejected.length} rejected — tars won't assume these</summary>${rejected.map(prefRow).join("")}</details>` : ""}
  `;
  $("#addPref").addEventListener("submit", async (e) => {
    e.preventDefault();
    await api("/prefs", { method: "POST", body: { statement: e.target.statement.value, domain: e.target.domain.value || "*" } });
    route();
  });
}

async function activityView() {
  const runs = await api("/runs");
  view.innerHTML = `
    <h1>Activity</h1>
    ${runs.map((r) => `
      <div class="card">
        <div class="spread"><a href="#/t/${esc(r.thread_id)}"><h3>${esc(r.thread_title)}</h3></a>
          <span class="pill ${r.status === "ok" ? "good" : r.status === "error" ? "bad" : "accent"}">${esc(r.status)}</span></div>
        <div class="muted small">${esc(r.trigger)} · ${ago(r.started_at)}</div>
        ${r.summary ? `<details><summary>Summary</summary><div class="md">${md(r.summary)}</div></details>` : ""}
        ${r.error ? `<div class="small" style="color:var(--bad)">${esc(r.error)}</div>` : ""}
      </div>`).join("") || `<div class="empty">No runs yet.</div>`}
  `;
}

// ---------------------------------------------------------------- router

async function route() {
  const h = location.hash || "#/";
  const tab = h.startsWith("#/threads") || h.startsWith("#/t/") ? "threads" : h.startsWith("#/taste") ? "taste" : h.startsWith("#/activity") ? "activity" : "inbox";
  document.querySelectorAll(".tabs a").forEach((a) => a.classList.toggle("on", a.dataset.tab === tab));
  try {
    const m = h.match(/^#\/t\/([\w-]+)/);
    if (m) await threadView(m[1]);
    else if (tab === "threads") await threadsView();
    else if (tab === "taste") await tasteView();
    else if (tab === "activity") await activityView();
    else await inboxView();
  } catch (err) {
    view.innerHTML = `<div class="empty">Couldn't load: ${esc(err.message)}</div>`;
  }
}

window.addEventListener("hashchange", () => { if (!location.hash.startsWith("#/t/")) threadTab = "finds"; route(); });

async function heartbeat() {
  try {
    const s = await api("/status");
    $("#pulse").hidden = !s.running.length;
  } catch { /* offline or unauthenticated */ }
}

$("#settingsBtn").addEventListener("click", () => { $("#tokenInput").value = getToken(); $("#settings").showModal(); });
$("#saveToken").addEventListener("click", () => { setToken($("#tokenInput").value.trim()); setTimeout(route, 0); });

if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
route(); heartbeat();
setInterval(heartbeat, 15000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) { route(); heartbeat(); } });
