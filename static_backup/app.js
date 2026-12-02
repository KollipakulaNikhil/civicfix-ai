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
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.hidden = false; setTimeout(() => (t.hidden = true), 3500); }
const badge = (v) => `<span class="badge ${esc(v)}">${esc(v)}</span>`;
const detailMsg = (r) => (r.data && (r.data.detail || r.data.message)) || "Request failed";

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
function logout() { state.token = null; state.user = null; localStorage.removeItem("cf_token"); showAuth(); }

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
  $("#who").innerHTML = `${esc(u.name)} <span class="badge info">${esc(u.role)}</span> <button id="logout">Sign out</button>`;
  $("#logout").onclick = logout;
  $("#nav").innerHTML = TABS[u.role].map(([v, l]) => `<button data-v="${v}">${l}</button>`).join("");
  document.querySelectorAll("#nav button").forEach((b) => (b.onclick = () => go(b.dataset.v)));
  $("#test-box").hidden = u.role !== "admin";
  go(TABS[u.role][0][0]);
}

/* ---------------- submit ---------------- */
const PRESETS = {
  malformed: { output_faults: [{ model: "*", stage: "extract", mode: "malformed_json", times: 1 }] },
  malformed_all: { output_faults: [{ model: "*", stage: "extract", mode: "malformed_json", times: 50 }] },
  timeout: { provider_faults: { "*": { kind: "timeout", times: 3 } } },
  outage: { provider_faults: { "*": { kind: "outage", times: 500 } } },
  creds: { provider_faults: { "*": { kind: "invalid_credentials", times: 1 } } },
  hallucinate: { output_faults: [{ model: "*", stage: "extract", mode: "hallucinate", times: 1 }] },
  naive: { force_models: { extract: "sim-local" } },
  nocache: {},
};
document.querySelectorAll(".chip").forEach((c) => (c.onclick = () => { $("#c-text").value = c.dataset.ex; state.idem = null; }));
let rec = null;
$("#btn-mic").onclick = () => {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) return toast("Speech recognition isn't supported in this browser. Type or upload a WAV file.");
  if (rec) { rec.stop(); return; }
  rec = new SR(); rec.lang = "en-IN"; rec.interimResults = false;
  $("#btn-mic").textContent = "■ Stop";
  rec.onresult = (ev) => { $("#c-transcript").value = Array.from(ev.results).map((r) => r[0].transcript).join(" "); };
  rec.onend = () => { rec = null; $("#btn-mic").textContent = "🎤 Speak"; };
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
  const p = $("#c-preset").value; if (p && state.user.role === "admin") fd.append("test_options", JSON.stringify({ ...PRESETS[p], no_cache: true }));
  const btn = $("#btn-submit"); btn.disabled = true; btn.textContent = "Processing…";
  $("#result").innerHTML = `<p class="muted">Running workflow…</p>`;
  const r = await api("/api/complaints", { method: "POST", body: fd });
  btn.disabled = false; btn.textContent = "Submit complaint";
  if (r.data && r.data.complaint !== undefined || (r.data && r.data.error)) { renderResult(r.data, r.status); if (r.data.saved) state.idem = null; }
  else { $("#result").innerHTML = `<div class="banner failed">${esc(detailMsg(r))}</div>`; }
};

function renderResult(d, status) {
  const c = d.complaint || {}; let h = "";
  const cls = !d.saved ? "failed" : d.pipeline_ok === false ? "failed" : c.status === "NEEDS_CLARIFICATION" || c.status === "PENDING_REVIEW" ? "warn" : "ok";
  h += `<div class="banner ${cls}">${esc(d.message || d.error || "")}${d.idempotent_replay ? " (duplicate submission prevented)" : ""}</div>`;
  if (c.ticket) {
    h += `<div class="kv"><b>Ticket</b><span><code>${esc(c.ticket)}</code> ${badge(c.status)} ${c.priority ? badge(c.priority) : ""} ${c.needs_officer_ack ? '<span class="badge warn">escalation awaiting officer</span>' : ""}</span>
      <b>Category</b><span>${esc(c.category || "—")}</span><b>Department</b><span>${esc(c.department || "not routed")}</span>
      <b>Location</b><span>${esc(c.location || "—")}</span><b>Severity</b><span>${esc(c.severity ?? "—")} ${c.hazard ? "⚠ hazard" : ""}</span>
      ${c.duplicate_of ? `<b>Merged into</b><span><code>${esc(c.duplicate_of)}</code></span>` : ""}<b>Reason</b><span>${esc(c.status_reason || "—")}</span></div>`;
  }
  if (c.clarification_questions?.length) {
    h += `<h3>Questions for you</h3><ul>${c.clarification_questions.map((q) => `<li>${esc(q)}</li>`).join("")}</ul>
      <form id="clar-form"><textarea id="clar-text" rows="2" placeholder="Your answer…" required></textarea><button class="primary">Send answer</button></form>`;
  }
  if (d.information_unavailable?.length) h += `<h3>Information we cannot provide</h3><ul>${d.information_unavailable.map((i) => `<li><b>${esc(i.requested)}</b> – ${esc(i.answer)}</li>`).join("")}</ul>`;
  if (d.grounded_answers?.length) h += `<h3>Ticket lookups (from database)</h3><ul>${d.grounded_answers.map((g) => `<li>${esc(g.ticket)}: ${g.status ? badge(g.status) : esc(g.note)}</li>`).join("")}</ul>`;
  if (d.grounding_corrections?.length) h += `<h3>Backend corrected the AI</h3><ul>${d.grounding_corrections.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>`;
  if (d.rejected_recommendations?.length) h += `<h3>AI recommendations rejected by business rules</h3><ul>${d.rejected_recommendations.map((n) => `<li><b>${esc(n.action)}</b> – ${esc(n.reason)}</li>`).join("")}</ul>`;
  if (d.stages?.length) {
    h += `<h3>Workflow timeline</h3><ul class="timeline">${d.stages.map((s) => `<li class="${esc(s.status)}"><span class="dot"></span><span><b>${esc(s.stage)}</b> ${s.model_id ? `<code>${esc(s.model_id)}</code>` : ""}<br><span class="muted">${esc(s.validation || "")}</span></span><span class="muted">${s.duration_ms ?? ""}${s.duration_ms != null ? " ms" : ""}</span></li>`).join("")}</ul>`;
  }
  if (d.verification?.comparison) {
    const f = d.verification.comparison.fields;
    h += `<h3>Multi-model verification ${badge(d.verification.outcome)}</h3><p class="muted">Models: ${esc(d.verification.models.join(" → "))}</p>
      <table><tr><th>Field</th><th>Primary</th><th>Verifier</th><th></th></tr>${Object.entries(f).map(([k, v]) => `<tr><td>${k}</td><td>${esc(v.primary)}</td><td>${esc(v.verifier)}</td><td>${v.agree ? "✓" : "✗"}</td></tr>`).join("")}</table>`;
  } else if (d.verification?.outcome) h += `<h3>Verification ${badge(d.verification.outcome)}</h3><p class="muted">${esc(d.verification.reason || "")}</p>`;
  if (d.rules?.results) h += `<h3>Business rules</h3><table>${d.rules.results.map((r) => `<tr><td>${esc(r.rule)}</td><td>${r.passed ? '<span class="ok">✓</span>' : '<span class="failed">✗</span>'}</td><td>${esc(r.detail)}${r.effect ? `<br><span class="muted">→ ${esc(r.effect)}</span>` : ""}</td></tr>`).join("")}</table>`;
  if (d.usage) h += `<h3>Cost</h3><p class="muted">${d.usage.input_tokens} in / ${d.usage.output_tokens} out tokens · est. $${(d.usage.estimated_cost_usd || 0).toFixed(6)} ${d.cached ? "· served from cache" : ""} ${d.reduced_processing ? "· reduced processing (budget)" : ""}${d.budget ? ` · your remaining today $${d.budget.user_remaining_usd}` : ""}</p>`;
  if (d.llm_events?.length) h += `<details><summary>Gateway events (${d.llm_events.length})</summary><pre>${esc(JSON.stringify(d.llm_events, null, 1))}</pre></details>`;
  if (d.extraction) h += `<details><summary>Validated structured output (JSON)</summary><pre>${esc(JSON.stringify(d.extraction, null, 2))}</pre></details>`;
  $("#result").innerHTML = h;
  const cf = $("#clar-form");
  if (cf) cf.onsubmit = async (e) => { e.preventDefault(); $("#result").innerHTML = `<p class="muted">Re-running workflow…</p>`;
    const r = await api(`/api/complaints/${c.id}/clarify`, { method: "POST", json: { text: $("#clar-text").value } }); renderResult(r.data, r.status); };
}

/* ---------------- lists ---------------- */
const rowHtml = (t, actions) => `<tr><td><code>${esc(t.ticket)}</code></td><td>${badge(t.status)}</td><td>${t.priority ? badge(t.priority) : "—"}</td><td>${esc(t.category || "—")}</td><td>${esc(t.location || "—")}</td><td>${esc(t.summary || "")}${t.report_count > 1 ? ` <span class="badge info">${t.report_count} reports</span>` : ""}${t.needs_officer_ack ? ' <span class="badge P1">P1 ack needed</span>' : ""}</td>${actions ? `<td>${actions(t)}</td>` : ""}</tr>`;
async function loadMine() {
  const r = await api("/api/complaints");
  $("#mine").innerHTML = r.data.complaints.length ? `<table><tr><th>Ticket</th><th>Status</th><th>Priority</th><th>Category</th><th>Location</th><th>Summary</th></tr>${r.data.complaints.map((t) => rowHtml(t)).join("")}</table>` : '<p class="muted">No complaints yet.</p>';
}
function officerActions(t) {
  const b = (s, l, extra = "") => `<button data-id="${t.id}" data-s="${s}" ${extra}>${l}</button>`;
  const out = [];
  if (t.status === "PENDING_REVIEW") out.push(b("OPEN", "Approve"), b("REJECTED", "Reject"));
  if (t.status === "OPEN") out.push(b("IN_PROGRESS", "Start"));
  if (["OPEN", "IN_PROGRESS"].includes(t.status)) out.push(b("RESOLVED", "Resolve"));
  if (t.needs_officer_ack) out.push(`<button data-id="${t.id}" data-ack="1">Confirm P1</button>`);
  return out.join(" ");
}
async function loadQueue() {
  const r = await api("/api/officer/queue?status=" + encodeURIComponent($("#q-status").value));
  if (!r.ok) { $("#queue").innerHTML = `<p class="err">${esc(detailMsg(r))}</p>`; return; }
  $("#queue").innerHTML = r.data.tickets.length ? `<table><tr><th>Ticket</th><th>Status</th><th>Priority</th><th>Category</th><th>Location</th><th>Summary</th><th>Actions</th></tr>${r.data.tickets.map((t) => rowHtml(t, officerActions)).join("")}</table>` : '<p class="muted">Queue is empty.</p>';
  $("#queue").querySelectorAll("button").forEach((b) => (b.onclick = async () => {
    const res = b.dataset.ack ? await api(`/api/officer/tickets/${b.dataset.id}/ack-escalation`, { method: "POST" })
      : await api(`/api/officer/tickets/${b.dataset.id}/status`, { method: "POST", json: { status: b.dataset.s } });
    toast(res.ok ? "Updated" : detailMsg(res)); loadQueue();
  }));
}
$("#q-refresh").onclick = loadQueue; $("#q-status").onchange = loadQueue;

/* ---------------- admin ---------------- */
async function loadAdmin() {
  const [u, m] = await Promise.all([api("/api/admin/usage"), api("/api/admin/models")]);
  const b = u.data.budget;
  $("#usage").innerHTML = `<div class="kv"><b>Project</b><span>$${b.project_spent_usd} of $${b.project_limit_usd}</span><b>Your daily</b><span>$${b.user_spent_today_usd} of $${b.user_limit_usd}</span><b>Cache</b><span>${u.data.cache.entries} entries, ${u.data.cache.hits} hits</span></div>
    <table><tr><th>Model</th><th>Calls</th><th>Errors</th><th>Tokens in/out</th><th>Cost</th></tr>${u.data.by_model.map((x) => `<tr><td>${esc(x.model_id)}</td><td>${x.calls}</td><td>${x.errors}</td><td>${x.in_tok}/${x.out_tok}</td><td>$${x.cost}</td></tr>`).join("")}</table>`;
  $("#models").innerHTML = `<p class="muted">Mode: <b>${esc(m.data.mode)}</b>${m.data.mode === "sim" ? " – offline simulated models (set API keys for live providers)" : ""}</p>
    <table><tr><th>ID</th><th>Vendor</th><th>Tier</th><th>Ctx</th><th>$/M in/out</th><th></th></tr>${m.data.models.map((x) => `<tr><td>${esc(x.id)}</td><td>${esc(x.vendor)}</td><td>${esc(x.tier)} q${x.quality}</td><td>${x.context_tokens}</td><td>${x.in_per_m}/${x.out_per_m}</td><td>${x.open_weight ? "open-weight" : ""}</td></tr>`).join("")}</table>`;
  loadAudit();
}
async function loadAudit() {
  const r = await api("/api/admin/audit?limit=60");
  $("#audit").innerHTML = `<table><tr><th>Time</th><th>Event</th><th>Actor</th><th>Model</th><th>Validation</th><th>Complaint</th></tr>${r.data.audit.map((a) => `<tr><td>${esc(a.ts)}</td><td>${esc(a.event)}</td><td>${esc(a.actor)}</td><td>${esc(a.model_id || "")}</td><td>${esc(a.validation || "")}</td><td>${a.complaint_id ?? ""}</td></tr>`).join("")}</table>`;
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
    d.results.map((x) => `<details><summary>${badge(x.result === "PASS" ? "ok" : "failed")} Task ${x.no}: ${esc(x.name)}</summary><ul>${x.checks.map((c) => `<li>${c.pass ? "✅" : "❌"} ${esc(c.check)}</li>`).join("")}</ul><pre>${esc(JSON.stringify(x.actual, null, 1))}</pre></details>`).join("");
};
boot();
