"use strict";
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const state = { token: localStorage.getItem("cf_token"), user: null, mode: "login", idem: null };

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (state.token) headers.Authorization = "Bearer " + state.token;
  if (opts.json) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const res = await fetch(path, { ...opts, headers });
  let data = null; try { data = await res.json(); } catch (_) {}
  if (res.status === 401 && state.token) { logout(); }
  return { ok: res.ok, status: res.status, data };
}
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.hidden = false; clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), 3500); }
const detailMsg = (r) => (r.data && (r.data.detail || r.data.message)) || "Request failed";

/* ---------------- html helpers ---------------- */
// "PENDING_REVIEW" -> "Pending review" (CSS classes keep the raw value)
const human = (v) => { const t = String(v ?? "").replace(/_/g, " ").toLowerCase(); return t.charAt(0).toUpperCase() + t.slice(1); };
const badge = (v) => `<span class="badge ${esc(v)}">${esc(/^P\d$/.test(v) ? v : human(v))}</span>`;
const table = (head, rows) => `<div class="table-wrap"><table><tr>${head.map((h) => `<th>${h}</th>`).join("")}</tr>${rows}</table></div>`;
const section = (title, body, open) => `<details class="section" ${open ? "open" : ""}><summary>${title}</summary><div>${body}</div></details>`;
const empty = (title, text = "") => `<div class="card empty"><p><b>${esc(title)}</b></p><p class="muted">${esc(text)}</p></div>`;
const note = (title, items) => items?.length ? `<div class="note"><h3>${title}</h3><ul>${items.join("")}</ul></div>` : "";

/* ---------------- auth ---------------- */
function showAuth() { hideAll(); $("#view-auth").hidden = false; $("#nav").hidden = $("#who").hidden = true; }
$("#auth-toggle").onclick = (e) => {
  e.preventDefault(); state.mode = state.mode === "login" ? "register" : "login";
  $("#auth-title").textContent = state.mode === "login" ? "Sign in" : "Create citizen account";
  $("#name-row").hidden = state.mode === "login";
  $("#auth-toggle").textContent = state.mode === "login" ? "Create a citizen account" : "I already have an account";
};
$("#auth-form").onsubmit = async (e) => {
  e.preventDefault(); $("#auth-err").textContent = "";
  const body = { email: $("#a-email").value, password: $("#a-pass").value };
  if (state.mode === "register") body.name = $("#a-name").value;
  const r = await api(`/api/auth/${state.mode}`, { method: "POST", json: body });
  if (!r.ok) { $("#auth-err").textContent = typeof r.data?.detail === "string" ? r.data.detail : "Check your details (password ≥ 8 chars)"; return; }
  state.token = r.data.token; localStorage.setItem("cf_token", state.token); boot();
};
document.querySelectorAll("[data-email]").forEach((b) => (b.onclick = () => {
  if (state.mode !== "login") $("#auth-toggle").click();
  $("#a-email").value = b.dataset.email; $("#a-pass").value = b.dataset.pass; $("#auth-err").textContent = "";
}));
function logout() { state.token = null; state.user = null; localStorage.removeItem("cf_token"); resetSubmit(); showAuth(); }

/* ---------------- shell ---------------- */
const TABS = { citizen: [["submit", "Report"], ["mine", "My complaints"]], officer: [["officer", "Queue"]],
  admin: [["submit", "Report"], ["officer", "All tickets"], ["admin", "Admin"]] };
function hideAll() { document.querySelectorAll("main > section").forEach((s) => (s.hidden = true)); }
function go(view) {
  hideAll(); $("#view-" + view).hidden = false;
  document.querySelectorAll("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.v === view));
  ({ mine: loadMine, officer: loadQueue, admin: loadAdmin }[view] || (() => {}))();
}
async function boot() {
  if (!state.token) return showAuth();
  const r = await api("/api/me"); if (!r.ok) return showAuth();
  state.user = r.data.user; const u = state.user;
  $("#who").hidden = $("#nav").hidden = false;
  $("#who").innerHTML = `<span>${esc(u.name)}</span> ${badge(u.role)} <button type="button" id="logout">Sign out</button>`;
  $("#logout").onclick = logout;
  $("#nav").innerHTML = TABS[u.role].map(([v, l]) => `<button type="button" data-v="${v}">${l}</button>`).join("");
  document.querySelectorAll("#nav button").forEach((b) => (b.onclick = () => go(b.dataset.v)));
  loadModels();
  go(TABS[u.role][0][0]);
}

/* ---------------- submit ---------------- */
/* model selection */
state.model = "";
const TIER = { strong: "Most accurate", balanced: "Balanced", fast: "Fastest" };
async function loadModels() {
  const r = await api("/api/models"); if (!r.ok) return;
  const list = [{ id: "", name: "Auto", sub: "Best fit for each report", tier: "smart" }].concat(r.data.models.map((m) => ({
    id: m.id, name: m.id.replace(/^sim-/, "").replace(/-/g, " "), sub: `${TIER[m.tier] || m.tier} · ${m.vendor}`,
    tier: m.tier, free: m.free, q: m.quality, ms: m.latency_ms })));
  $("#model-cards").innerHTML = list.map((m) => `<button type="button" role="radio" class="mcard ${m.id === state.model ? "on" : ""}" data-m="${esc(m.id)}" aria-checked="${m.id === state.model}">
    <span class="mc-top"><b>${esc(m.name)}</b>${m.free ? '<i class="tag">Free</i>' : ""}</span><span class="mc-sub">${esc(m.sub)}</span>
    ${m.q ? `<span class="mc-meter" title="Quality ${m.q}/5"><u style="width:${m.q * 20}%"></u></span><span class="mc-sub">~${m.ms} ms</span>` : ""}</button>`).join("");
  $("#model-cards").querySelectorAll(".mcard").forEach((b) => (b.onclick = () => {
    state.model = b.dataset.m; state.idem = null;
    $("#model-cards").querySelectorAll(".mcard").forEach((x) => { const on = x === b; x.classList.toggle("on", on); x.setAttribute("aria-checked", on); });
    $("#mp-hint").textContent = state.model ? "Using " + b.querySelector("b").textContent : "Auto picks the best fit";
  }));
}
const emptyResult = $("#result").innerHTML;
const fileHints = [...document.querySelectorAll('input[type="file"]')].map((input) => {
  const label = $(`[data-for="${input.id}"]`), hint = label.textContent;
  input.onchange = () => (label.textContent = input.files[0]?.name || hint);
  return input;
});
// clear the form and result so the next user on this browser starts fresh
function resetSubmit() {
  $("#submit-form").reset(); fileHints.forEach((i) => i.onchange());
  $("#result").innerHTML = emptyResult; $("#queue").innerHTML = $("#mine").innerHTML = ""; state.idem = null;
}
document.querySelectorAll("[data-ex]").forEach((c) => (c.onclick = () => { $("#c-text").value = c.dataset.ex; state.idem = null; }));
let rec = null;
$("#btn-mic").onclick = () => {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) return toast("Speech recognition isn't supported in this browser. Type or upload a WAV file.");
  if (rec) { rec.stop(); return; }
  rec = new SR(); rec.lang = "en-IN"; rec.interimResults = false;
  $("#btn-mic").textContent = "■ Stop"; $("#btn-mic").classList.add("on");
  rec.onresult = (ev) => { $("#c-transcript").value = Array.from(ev.results).map((r) => r[0].transcript).join(" "); };
  rec.onend = () => { rec = null; $("#btn-mic").textContent = "🎤 Speak"; $("#btn-mic").classList.remove("on"); };
  rec.start();
};
$("#submit-form").onsubmit = async (e) => {
  e.preventDefault();
  const fd = new FormData();
  fd.append("text", $("#c-text").value); fd.append("transcript", $("#c-transcript").value);
  fd.append("image_caption", $("#c-caption").value);
  state.idem = state.idem || (crypto.randomUUID ? crypto.randomUUID() : String(Date.now()));
  fd.append("idempotency_key", state.idem);       // protects against double-clicks / retries
  if ($("#c-image").files[0]) fd.append("image", $("#c-image").files[0]);
  if ($("#c-audio").files[0]) fd.append("audio", $("#c-audio").files[0]);
  if (state.model) fd.append("model", state.model);
  const btn = $("#btn-submit"); btn.disabled = true; btn.textContent = "Processing…";
  $("#result").innerHTML = `<div class="empty"><p><b>Running the workflow…</b></p><p class="muted">Reading, double-checking and applying rules.</p></div>`;
  const r = await api("/api/complaints", { method: "POST", body: fd });
  btn.disabled = false; btn.textContent = "Submit complaint";
  if (r.data && r.data.complaint !== undefined || (r.data && r.data.error)) { renderResult(r.data, r.status); if (r.data.saved) state.idem = null; }
  else { $("#result").innerHTML = `<div class="banner failed">${esc(detailMsg(r))}</div>`; }
  if (window.innerWidth <= 860) $("#result-card").scrollIntoView({ behavior: "smooth" });
};

/* ---------------- shared result blocks ---------------- */
function verificationHtml(v) {
  if (!v?.outcome) return "";
  const body = v.comparison
    ? `<p class="muted">Models: ${esc(v.models.join(" → "))}</p>` + table(["Field", "First model", "Second model", "Match"],
      Object.entries(v.comparison.fields).map(([k, f]) => `<tr><td>${esc(human(k))}</td><td>${esc(f.primary ?? "—")}</td><td>${esc(f.verifier ?? "—")}</td><td>${f.agree ? '<span class="ok">✓ Yes</span>' : '<span class="failed">✗ No</span>'}</td></tr>`).join(""))
    : `<p class="muted">${esc(v.reason || "No comparison available.")}</p>`;
  return section(`AI double-check ${badge(v.outcome)}`, body, true);
}
function rulesHtml(rules) {
  if (!rules?.results) return "";
  const failed = rules.results.filter((r) => !r.passed).length;
  return section(`Business rules <span class="badge ${failed ? "warn" : "ok"}">${failed ? `${failed} flagged` : "All passed"}</span>`,
    table(["Rule", "Passed", "Detail"], rules.results.map((r) => `<tr><td>${esc(r.rule)}</td><td>${r.passed ? '<span class="ok">✓</span>' : '<span class="failed">✗</span>'}</td><td>${esc(r.detail)}${r.effect ? `<br><span class="muted">→ ${esc(r.effect)}</span>` : ""}</td></tr>`).join("")), failed > 0);
}

/* ---------------- submit result ---------------- */
function tokensHtml(d) {
  const u = d.usage, total = (u.input_tokens || 0) + (u.output_tokens || 0);
  return `<div class="tokens"><div class="tk-total"><b>${total.toLocaleString()}</b><span>tokens used</span></div>
    <div><b>${(u.input_tokens || 0).toLocaleString()}</b><span>input</span></div><div><b>${(u.output_tokens || 0).toLocaleString()}</b><span>output</span></div>
    <div><b>$${(u.estimated_cost_usd || 0).toFixed(6)}</b><span>est. cost</span></div></div>
    <p class="muted">${d.cached ? "Served from cache · " : ""}${d.reduced_processing ? "Reduced processing (budget) · " : ""}${d.budget ? `Your remaining today $${d.budget.user_remaining_usd}` : ""}</p>`;
}
function modelFailedHtml(d) {
  const alts = (d.alternative_models || []).map((m) => `<button type="button" class="primary" data-retry="${esc(m)}">Try ${esc(m.replace(/^sim-/, ""))}</button>`).join(" ");
  return `<div class="failpanel"><h3>⚠ ${esc(d.failed_model)} is not working</h3>
    <p>Your complaint is saved. Choose another model to continue — tokens used so far are shown below.</p>
    <div class="row">${alts || '<span class="muted">No other model is available right now. Try again later.</span>'}</div></div>`;
}
function renderResult(d, status) {
  const c = d.complaint || {}; let h = "";
  const cls = !d.saved ? "failed" : d.pipeline_ok === false ? "failed" : c.status === "NEEDS_CLARIFICATION" || c.status === "PENDING_REVIEW" ? "warn" : "ok";
  h += `<div class="banner ${cls}">${esc(d.message || d.error || detailMsg({ data: d }))}${d.idempotent_replay ? " (duplicate submission prevented)" : ""}</div>`;
  if (c.ticket) {
    const fact = (k, v) => `<div><dt>${k}</dt><dd>${esc(v)}</dd></div>`;
    h += `<div class="ticket-head"><span class="ticket-no">${esc(c.ticket)}</span> ${badge(c.status)} ${c.priority ? badge(c.priority) : ""} ${c.needs_officer_ack ? '<span class="badge warn">Escalation awaiting officer</span>' : ""}</div>
      <dl class="facts">${fact("Category", c.category ? human(c.category) : "—")}${fact("Department", c.department || "Not routed")}${fact("Location", c.location || "—")}
      ${fact("Severity (1–5)", `${c.severity ?? "—"}${c.hazard ? " · ⚠ Hazard" : ""}`)}${c.duplicate_of ? fact("Merged into", c.duplicate_of) : ""}</dl>
      ${c.status_reason ? `<p class="muted">Reason: ${esc(c.status_reason)}</p>` : ""}`;
  }
  if (c.clarification_questions?.length) {
    h += `<div class="clarify"><h3>We need a little more information</h3><ul>${c.clarification_questions.map((q) => `<li>${esc(q)}</li>`).join("")}</ul>
      <form id="clar-form"><textarea id="clar-text" rows="2" placeholder="Your answer" aria-label="Your answer" required></textarea><button class="primary">Send answer</button></form></div>`;
  }
  h += note("Information we cannot provide", d.information_unavailable?.map((i) => `<li><b>${esc(i.requested)}</b>: ${esc(i.answer)}</li>`));
  h += note("Ticket lookups (from database)", d.grounded_answers?.map((g) => `<li>${esc(g.ticket)}: ${g.status ? badge(g.status) : esc(g.note)}</li>`));
  h += note("Backend corrected the AI", d.grounding_corrections?.map((n) => `<li>${esc(n)}</li>`));
  h += note("AI recommendations rejected by business rules", d.rejected_recommendations?.map((n) => `<li><b>${esc(n.action)}</b>: ${esc(n.reason)}</li>`));
  if (d.stages?.length) {
    h += section("Workflow steps", `<ul class="timeline">${d.stages.map((s) => `<li class="${esc(s.status)}"><span class="dot"></span><span><b>${esc(human(s.stage))}</b> ${s.model_id ? `<code>${esc(s.model_id)}</code>` : ""}<br><span class="muted">${esc(human(s.status))}${s.validation && s.validation !== "n/a" ? ` · ${esc(human(s.validation))}` : ""}</span></span><span class="muted">${s.duration_ms != null ? `${esc(s.duration_ms)} ms` : ""}</span></li>`).join("")}</ul>`, true);
  }
  h += verificationHtml(d.verification);
  h += rulesHtml(d.rules);
  if (d.llm_events?.length) h += section(`Gateway events (${d.llm_events.length})`, `<pre>${esc(JSON.stringify(d.llm_events, null, 1))}</pre>`);
  if (d.extraction) h += section("Validated structured output (JSON)", `<pre>${esc(JSON.stringify(d.extraction, null, 2))}</pre>`);
  if (d.usage) h += tokensHtml(d);
  if (d.error === "MODEL_FAILED") h = modelFailedHtml(d) + h;
  $("#result").innerHTML = h;
  document.querySelectorAll("[data-retry]").forEach((b) => (b.onclick = async () => {
    $("#result").innerHTML = `<div class="empty"><p><b>Retrying with ${esc(b.dataset.retry)}…</b></p></div>`;
    const r = await api(`/api/complaints/${d.complaint.id}/retry`, { method: "POST", json: { model: b.dataset.retry } });
    if (r.data && (r.data.complaint !== undefined || r.data.error)) renderResult(r.data, r.status);
    else $("#result").innerHTML = `<div class="banner failed">${esc(detailMsg(r))}</div>`;
  }));
  const cf = $("#clar-form");
  if (cf) cf.onsubmit = async (e) => { e.preventDefault(); const text = $("#clar-text").value; $("#result").innerHTML = `<p class="muted">Re-running workflow…</p>`;
    const r = await api(`/api/complaints/${c.id}/clarify`, { method: "POST", json: { text } }); renderResult(r.data || {}, r.status); };
}

/* ---------------- ticket lists ---------------- */
const CATEGORIES = ["pothole", "garbage", "water_leakage", "streetlight", "drainage", "other"];
function ticketHtml(t, actions = "") {
  return `<article class="card ticket pri-${esc(t.priority)}">
    <div class="ticket-head"><span class="ticket-no">${esc(t.ticket)}</span> ${badge(t.status)} ${t.priority ? badge(t.priority) : ""}
      ${t.report_count > 1 ? `<span class="badge info">${t.report_count} reports</span>` : ""}${t.hazard ? '<span class="badge warn">⚠ Hazard</span>' : ""}${t.needs_officer_ack ? '<span class="badge P1">P1 confirmation needed</span>' : ""}</div>
    <p class="summary">${esc(t.summary || "No summary available")}</p>
    <div class="meta"><span>Category: ${esc(t.category ? human(t.category) : "—")}</span><span>Location: ${esc(t.location || "—")}</span><span>Department: ${esc(t.department || "Not routed")}</span></div>
    ${t.duplicate_of ? `<p class="muted">Merged into ${esc(t.duplicate_of)}</p>` : ""}
    <div class="actions">${actions}<span class="spacer"></span><button type="button" data-view="${t.id}" aria-expanded="false">View details</button></div>
    <div class="detail" hidden></div></article>`;
}
async function toggleDetail(btn) {
  const box = btn.closest(".ticket").querySelector(".detail");
  const open = box.hidden;
  box.hidden = !open; btn.textContent = open ? "Hide details" : "View details"; btn.setAttribute("aria-expanded", open);
  if (!open) return;
  box.innerHTML = '<p class="muted">Loading…</p>';
  const r = await api(`/api/complaints/${btn.dataset.view}`);
  if (!r.ok) { box.innerHTML = `<p class="err">${esc(detailMsg(r))}</p>`; return; }
  const d = r.data, c = d.complaint;
  let h = c.status_reason ? `<div class="note"><h3>Status reason</h3><p>${esc(c.status_reason)}</p></div>` : "";
  if (d.raw_text !== undefined) h += `<div class="note"><h3>Original complaint</h3><pre>${esc(d.raw_text || "(no text)")}</pre></div>`;
  h += note("Questions waiting for an answer", c.clarification_questions.map((q) => `<li>${esc(q)}</li>`));
  h += verificationHtml(d.verification) + rulesHtml(d.rules);
  if (d.extraction) h += section("Structured output (JSON)", `<pre>${esc(JSON.stringify(d.extraction, null, 2))}</pre>`);
  box.innerHTML = h || '<p class="muted">No further details recorded.</p>';
}
const bindDetails = (root) => root.querySelectorAll("[data-view]").forEach((b) => (b.onclick = () => toggleDetail(b)));

async function loadMine() {
  const r = await api("/api/complaints");
  if (!r.ok) { $("#mine").innerHTML = `<p class="err">${esc(detailMsg(r))}</p>`; return; }
  $("#mine").innerHTML = r.data.complaints.length ? `<div class="tickets">${r.data.complaints.map((t) => ticketHtml(t)).join("")}</div>` : empty("No complaints yet", "Use the Report tab to file your first one.");
  bindDetails($("#mine"));
}
function officerActions(t) {
  const b = (s, l, cls = "") => `<button type="button" class="${cls}" data-id="${t.id}" data-s="${s}">${l}</button>`;
  const out = [];
  if (t.status === "PENDING_REVIEW") {
    out.push(`<select aria-label="Category for ${esc(t.ticket)}" data-cat="${t.id}"><option value="">Choose category</option>${CATEGORIES.map((x) => `<option value="${x}" ${x === t.category ? "selected" : ""}>${human(x)}</option>`).join("")}</select>`,
      b("OPEN", "Approve", "primary"), b("REJECTED", "Reject", "danger"));
  }
  if (t.status === "OPEN") out.push(b("IN_PROGRESS", "Start work", "primary"));
  if (["OPEN", "IN_PROGRESS"].includes(t.status)) out.push(b("RESOLVED", "Resolve"));
  if (t.needs_officer_ack) out.push(`<button type="button" class="danger" data-id="${t.id}" data-ack="1">Confirm P1</button>`);
  return out.join(" ");
}
async function loadQueue() {
  const r = await api("/api/officer/queue?status=" + encodeURIComponent($("#q-status").value));
  if (!r.ok) { $("#q-count").textContent = ""; $("#queue").innerHTML = `<p class="err">${esc(detailMsg(r))}</p>`; return; }
  const list = r.data.tickets, review = list.filter((t) => t.status === "PENDING_REVIEW").length;
  $("#q-count").textContent = `${list.length} ticket${list.length === 1 ? "" : "s"}${review ? ` · ${review} waiting for review` : ""} · highest priority first`;
  $("#queue").innerHTML = list.length ? `<div class="tickets">${list.map((t) => ticketHtml(t, officerActions(t))).join("")}</div>` : empty("Queue is empty", "No tickets match this filter.");
  bindDetails($("#queue"));
  $("#queue").querySelectorAll("button[data-id]").forEach((b) => (b.onclick = async () => {
    const body = { status: b.dataset.s };
    if (b.dataset.s === "OPEN") {
      body.category = $(`[data-cat="${b.dataset.id}"]`)?.value;
      if (!body.category) return toast("Choose a category before approving.");
    }
    b.disabled = true;
    const res = b.dataset.ack ? await api(`/api/officer/tickets/${b.dataset.id}/ack-escalation`, { method: "POST" })
      : await api(`/api/officer/tickets/${b.dataset.id}/status`, { method: "POST", json: body });
    toast(res.ok ? "Ticket updated" : detailMsg(res)); loadQueue();
  }));
}
$("#q-refresh").onclick = loadQueue; $("#q-status").onchange = loadQueue;

/* ---------------- admin ---------------- */
async function loadAdmin() {
  const [u, m] = await Promise.all([api("/api/admin/usage"), api("/api/admin/models")]);
  const b = u.data.budget;
  $("#usage").innerHTML = `<div class="kv"><b>Project</b><span>$${b.project_spent_usd} of $${b.project_limit_usd}</span><b>Your daily</b><span>$${b.user_spent_today_usd} of $${b.user_limit_usd}</span><b>Cache</b><span>${u.data.cache.entries} entries, ${u.data.cache.hits} hits</span></div>` +
    table(["Model", "Calls", "Errors", "Tokens in/out", "Cost"], u.data.by_model.map((x) => `<tr><td>${esc(x.model_id)}</td><td>${x.calls}</td><td>${x.errors}</td><td>${x.in_tok}/${x.out_tok}</td><td>$${x.cost}</td></tr>`).join(""));
  $("#models").innerHTML = `<p class="muted">Mode: <b>${esc(m.data.mode)}</b>${m.data.mode === "sim" ? " – offline simulated models (set API keys for live providers)" : ""}</p>` +
    table(["ID", "Vendor", "Tier", "Context", "$/M in/out", ""], m.data.models.map((x) => `<tr><td>${esc(x.id)}</td><td>${esc(x.vendor)}</td><td>${esc(x.tier)} q${x.quality}</td><td>${x.context_tokens}</td><td>${x.in_per_m}/${x.out_per_m}</td><td>${x.open_weight ? "open-weight" : ""}</td></tr>`).join(""));
  loadAudit();
}
async function loadAudit() {
  const r = await api("/api/admin/audit?limit=60");
  $("#audit").innerHTML = table(["Time", "Event", "Actor", "Model", "Validation", "Complaint"], r.data.audit.map((a) => `<tr><td>${esc(a.ts)}</td><td>${esc(a.event)}</td><td>${esc(a.actor)}</td><td>${esc(a.model_id || "")}</td><td>${esc(a.validation || "")}</td><td>${a.complaint_id ?? ""}</td></tr>`).join(""));
}
$("#a-refresh").onclick = loadAudit;
$("#budget-form").onsubmit = async (e) => { e.preventDefault();
  const r = await api("/api/admin/budget", { method: "PUT", json: { scope: $("#b-scope").value, limit_usd: parseFloat($("#b-limit").value) } });
  toast(r.ok ? "Budget updated" : detailMsg(r)); loadAdmin(); };
$("#btn-eval").onclick = async () => {
  $("#btn-eval").disabled = true; $("#eval-status").textContent = "Running 10 tasks…";
  const r = await api("/api/admin/evaluation/run", { method: "POST" });
  $("#btn-eval").disabled = false; $("#eval-status").textContent = "";
  if (!r.ok) return ($("#eval").innerHTML = `<p class="err">${esc(detailMsg(r))}</p>`);
  const d = r.data;
  $("#eval").innerHTML = `<div class="banner ${d.mandatory_passed === 10 ? "ok" : "failed"}">Mandatory tasks passed: ${d.mandatory_passed}/10 (mode: ${esc(d.mode)})</div>` +
    d.results.map((x) => section(`<span class="badge ${x.result === "PASS" ? "ok" : "failed"}">${esc(x.result)}</span> Task ${x.no}: ${esc(x.name)}`, `<ul>${x.checks.map((c) => `<li>${c.pass ? "✅" : "❌"} ${esc(c.check)}</li>`).join("")}</ul><pre>${esc(JSON.stringify(x.actual, null, 1))}</pre>`)).join("");
};
boot();
