// Dashboard: súhrn stavu orchestrátora na jednej stránke.
// Používa api(), esc(), badge(), LABEL, fmtTime(), fmtDuration() z index.html,
// fmtTok(), fmtUsd(), PROVIDERS, provSlot() zo stats.js a Collapse z collapse.js.
const Dashboard = (() => {
  let root = null, body = null, timer = null, ticks = 0;
  const d = { tasks: [], stats: null, agents: [], cli: null, sessions: null, nodes: [] };

  const today = iso => iso && new Date(iso).toDateString() === new Date().toDateString();
  const ACTIVE = new Set(["draft", "planning", "queued", "running", "pending"]);

  async function get(path) {
    const r = await api(path);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    return r.json();
  }

  // Úlohy a relácie sa menia často, štatistiky menej, stav CLI (spúšťa procesy na serveri) zriedka.
  async function load() {
    const tz = -new Date().getTimezoneOffset();
    const jobs = [get("/api/tasks?limit=50").then(v => { d.tasks = v; })];
    if (ticks % 3 === 0) jobs.push(
      get(`/api/stats?days=7&tz_offset=${tz}`).then(v => { d.stats = v; }),
      get("/api/claude-sessions?limit=30").then(v => { d.sessions = v; }).catch(() => { d.sessions = null; }),
      get("/api/nodes").then(v => { d.nodes = v; }),
      get("/api/agents").then(v => { d.agents = v; }),
    );
    if (ticks % 24 === 0) jobs.push(get("/api/cli").then(v => { d.cli = v; }).catch(() => { d.cli = null; }));
    ticks++;
    await Promise.all(jobs);
  }

  // --- časti ----------------------------------------------------------------

  function progress(t) {
    const subs = t.stages.flatMap(s => s.subtasks);
    const done = subs.filter(s => ["succeeded", "skipped"].includes(s.status)).length;
    const stage = t.stages.find(s => !["completed", "skipped"].includes(s.status));
    return { done, total: subs.length, stage };
  }

  function kpis() {
    const running = d.tasks.filter(t => ACTIVE.has(t.status)).length;
    const doneToday = d.tasks.filter(t => t.status === "completed" && today(t.finished_at)).length;
    const failedToday = d.tasks.filter(t => ["failed", "cancelled"].includes(t.status) && today(t.finished_at)).length;
    const dayKey = new Date().toLocaleDateString("sv");
    const td = d.stats?.by_day.find(r => r.day === dayKey);
    const ss = d.sessions?.sessions || [];
    const sWork = ss.filter(s => s.state === "active").length, sOpen = ss.filter(s => s.state === "open").length;
    const kpi = (label, value, sub, tone = "") =>
      `<div class="kpi ${tone}"><div class="kpi-l">${label}</div><div class="kpi-v">${value}</div><div class="kpi-s">${sub}</div></div>`;
    return `<div class="kpis">
      ${kpi("Bežiace úlohy", running, running ? "práve sa spracúvajú" : "nič nebeží", running ? "tone-run" : "")}
      ${kpi("Hotové dnes", doneToday, `z ${d.tasks.filter(t => today(t.created_at)).length} zadaných dnes`, doneToday ? "tone-ok" : "")}
      ${kpi("Zlyhané dnes", failedToday, failedToday ? "pozri Úlohy" : "bez chýb", failedToday ? "tone-fail" : "")}
      ${kpi("Tokeny dnes", fmtTok(td?.tokens || 0), td ? `${td.calls} volaní${td.cost_usd ? ` · ${fmtUsd(td.cost_usd)} API ekv.` : ""}` : "zatiaľ bez volaní")}
      ${kpi("Relácie Claude Code", sWork, d.sessions?.available ? `pracuje · ${sOpen} otvorených` : "prehľad nie je dostupný", sWork ? "tone-ok" : "")}
    </div>`;
  }

  function taskRow(t, withProgress) {
    const p = progress(t);
    const pct = p.total ? Math.round(100 * p.done / p.total) : 0;
    const dur = t.finished_at ? fmtDuration(new Date(t.finished_at) - new Date(t.created_at)) : fmtDuration(Date.now() - new Date(t.created_at));
    return `<a class="trow" href="#/ulohy/${esc(t.id)}">
      <div class="trow-main"><b>${esc(t.title)}</b>
        <div class="muted small">${t.source && t.source.type === "claude_session" ? `relácia Claude Code${t.source.hostname ? ` @ ${esc(t.source.hostname)}` : ""} · ` : ""}${esc(fmtTime(t.created_at))} · ${t.finished_at ? "trvanie" : "beží"} ${dur}${withProgress && p.stage ? ` · etapa: ${esc(p.stage.title)}` : ""}</div>
        ${withProgress ? `<div class="meter" role="progressbar" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100" aria-label="Hotové tásky">
          <span style="width:${pct}%"></span></div><div class="muted small">${p.done} z ${p.total} táskov</div>` : ""}
      </div>${badge(t.status)}</a>`;
  }

  function running() {
    const list = d.tasks.filter(t => ACTIVE.has(t.status));
    return `<section class="panel" data-collapse="dashboard:running"><h2>Práve beží <span class="pill ${list.length ? "warn" : ""}">${list.length}</span></h2>
      ${list.length ? `<div class="tlist">${list.map(t => taskRow(t, true)).join("")}</div>`
        : `<p class="muted">Žiadna úloha práve nebeží. Novú zadáš hore.</p>`}</section>`;
  }

  function recent() {
    const list = d.tasks.filter(t => !ACTIVE.has(t.status)).slice(0, 6);
    return `<section class="panel" data-collapse="dashboard:recent"><h2>Posledné úlohy <a class="h-link" href="#/ulohy">všetky</a></h2>
      ${list.length ? `<div class="tlist">${list.map(t => taskRow(t, false)).join("")}</div>` : `<p class="muted">Zatiaľ žiadne dokončené úlohy.</p>`}</section>`;
  }

  function activity() {
    const rows = d.stats?.by_day || [];
    // Doplň chýbajúce dni, aby os ukazovala celý týždeň.
    const byDay = Object.fromEntries(rows.map(r => [r.day, r]));
    const days = [...Array(7)].map((_, i) => { const x = new Date(); x.setDate(x.getDate() - 6 + i); return x.toLocaleDateString("sv"); });
    const filled = days.map(k => byDay[k] || { day: k, tokens: 0, calls: 0, cost_usd: 0, by_provider: {} });
    const max = Math.max(...filled.map(r => r.tokens), 1);
    const provs = Object.keys(PROVIDERS).filter(p => filled.some(r => r.by_provider[p]));
    const legend = provs.length > 1 ? `<div class="legend">${provs.map(p => `<span><span class="dot s${provSlot(p)}"></span>${PROVIDERS[p].label}</span>`).join("")}</div>` : "";
    const cols = filled.map(r => {
      const segs = provs.filter(p => r.by_provider[p]).map(p =>
        `<span class="cseg s${provSlot(p)}" style="height:${(100 * r.by_provider[p] / max).toFixed(2)}%"></span>`).join("");
      const label = new Date(r.day + "T12:00").toLocaleDateString("sk", { weekday: "short", day: "numeric", month: "numeric" });
      const tipText = `${label}|${fmtTok(r.tokens)} tokenov · ${r.calls} volaní${r.cost_usd ? ` · ${fmtUsd(r.cost_usd)}` : ""}|${provs.filter(p => r.by_provider[p]).map(p => `${PROVIDERS[p].label}: ${fmtTok(r.by_provider[p])}`).join("|")}`;
      return `<div class="col" data-tip="${esc(tipText)}"><div class="stack">${segs}</div><div class="cl">${esc(new Date(r.day + "T12:00").toLocaleDateString("sk", { weekday: "short" }))}</div></div>`;
    }).join("");
    const t = d.stats?.totals;
    return `<section class="panel" data-collapse="dashboard:activity"><h2>Spotreba za 7 dní <a class="h-link" href="#/statistiky">štatistiky</a></h2>
      ${t ? `<div class="muted small">${fmtTok(t.tokens)} tokenov · ${t.calls} volaní · ${t.tasks} úloh${t.cost_usd ? ` · ${fmtUsd(t.cost_usd)} API ekv.` : ""}</div>` : ""}
      ${legend}<div class="cols dash-cols" aria-label="Tokeny po dňoch za posledných 7 dní">${cols}</div>
      <div class="muted small">Najviac za deň: ${fmtTok(max)} tokenov</div></section>`;
  }

  function limits() {
    const rl = d.stats?.limits?.claude || {};
    const kinds = { five_hour: "5-hodinový", seven_day: "Týždenný", seven_day_opus: "Týždenný (Opus)" };
    const st = { allowed: ["v poriadku", "good"], allowed_warning: ["blíži sa", "warn"], rejected: ["vyčerpaný", "bad"] };
    const claude = d.cli?.find(c => c.name === "claude");
    const sub = claude?.auth?.subscriptionType;
    const rows = Object.entries(rl).map(([k, v]) => {
      const [label, cls] = st[v.status] || [v.status || "neznámy", ""];
      const pct = typeof v.utilization === "number" ? Math.round(v.utilization * (v.utilization <= 1 ? 100 : 1)) : null;
      const reset = v.resetsAt ? new Date(v.resetsAt * (v.resetsAt < 1e12 ? 1000 : 1)) : null;
      return `<div class="lim"><div class="row"><b>${esc(kinds[k] || k)}</b><span class="pill ${cls}">${esc(label)}</span></div>
        ${pct != null ? `<div class="meter ${cls}"><span style="width:${Math.min(pct, 100)}%"></span></div>` : ""}
        <div class="muted small">${pct != null ? `využité ${pct} %` : ""}${pct != null && reset ? " · " : ""}${reset ? `obnoví sa ${esc(fmtTime(reset.toISOString()))}` : ""}</div></div>`;
    }).join("");
    const recentHit = d.stats?.limits?.rate_limited_recent?.length;
    return `<section class="panel" data-collapse="dashboard:limits"><h2>Limity predplatného Claude</h2>
      ${sub ? `<p class="small">Predplatné <b>${esc(sub)}</b></p>` : claude && claude.logged_in === false ? `<p class="small"><span class="pill bad">neprihlásené</span> <a href="#/nastavenia">prihlásiť v Nastaveniach</a></p>` : ""}
      ${rows || `<p class="muted small">Stav limitov sa zobrazí po prvej úlohe cez predplatné (od reštartu servera).</p>`}
      ${recentHit ? `<div class="note warn small">${recentHit}× narazené na limit za posledné obdobie</div>` : ""}</section>`;
  }

  function agents() {
    const cliRows = (d.cli || []).map(c => {
      const [label, cls] = c.state === "logged_in" ? ["prihlásené", "good"] : c.state === "logged_out" ? ["neprihlásené", "bad"]
        : c.state === "missing" ? ["nenainštalované", ""] : [c.state || "?", ""];
      return `<li class="row"><span>${esc(c.label)}</span><span class="pill ${cls}">${label}</span></li>`;
    }).join("");
    const agentRows = d.agents.map(a => `<li class="row"><span><span class="dot s${provSlot(a.kind === "claude" ? "claude-api" : a.kind)}"></span><b>${esc(a.name)}</b>
        <span class="muted small">${esc(a.model || a.kind)}</span></span><span class="muted small">${esc(a.node)}</span></li>`).join("");
    return `<section class="panel" data-collapse="dashboard:agents"><h2>Agenti a modely <span class="pill">${d.agents.length}</span> <a class="h-link" href="#/nastavenia">nastaviť</a></h2>
      ${agentRows ? `<ul class="plain dlist">${agentRows}</ul>` : `<p class="muted small">Žiadny aktívny agent.</p>`}
      ${cliRows ? `<h3>CLI predplatného</h3><ul class="plain dlist">${cliRows}</ul>` : ""}</section>`;
  }

  function nodes() {
    if (!d.nodes.length) return "";
    const rows = d.nodes.map(n => {
      const age = n.last_seen_at ? Date.now() - new Date(n.last_seen_at) : Infinity;
      const online = n.role === "server" || age < 5 * 60 * 1000;
      return `<li class="row"><span><span class="status-dot ${online ? "on" : ""}" aria-hidden="true"></span><b>${esc(n.hostname)}</b>
        <span class="muted small">${esc(n.os || "")} · ${esc(n.role)}</span></span>
        <span class="muted small">${online ? "online" : `naposledy ${esc(fmtTime(n.last_seen_at))}`}</span></li>`;
    }).join("");
    return `<section class="panel" data-collapse="dashboard:nodes"><h2>Uzly v LAN</h2><ul class="plain dlist">${rows}</ul></section>`;
  }

  function sessions() {
    const s = d.sessions;
    if (!s || !s.available) return "";
    const list = s.sessions.filter(x => x.state !== "idle").slice(0, 5);
    const label = { active: ["pracuje", "good"], open: ["otvorená", ""] };
    return `<section class="panel" data-collapse="dashboard:sessions"><h2>Relácie Claude Code <a class="h-link" href="#/relacie">všetky</a></h2>
      ${list.length ? `<ul class="plain dlist">${list.map(x => `<li class="row"><span class="sess-name"><b>${esc(x.project_name || "?")}</b>
          <span class="muted small">${esc(x.title || x.first_prompt || "")}</span></span>
          <span class="pill ${label[x.state]?.[1] || ""}">${label[x.state]?.[0] || esc(x.state)}</span></li>`).join("")}</ul>`
        : `<p class="muted small">Žiadna relácia práve nebeží.</p>`}</section>`;
  }

  function render() {
    const y = window.scrollY;
    body.innerHTML = `${kpis()}
      <div class="dash-grid">
        <div class="dash-col">${running()}${activity()}${recent()}</div>
        <div class="dash-col">${limits()}${agents()}${sessions()}${nodes()}</div>
      </div>`;
    window.scrollTo(0, y);
  }

  async function refresh() {
    if (!root || root.hidden) return stop();
    try { await load(); render(); document.getElementById("dash-updated").textContent = `aktualizované ${new Date().toLocaleTimeString("sk")}`; }
    catch (e) {
      if (e.message !== "unauthorized") document.getElementById("dash-updated").textContent = `nepodarilo sa načítať: ${e.message}`;
    }
  }
  function stop() { clearInterval(timer); timer = null; }

  function onMove(e) {
    const col = e.target.closest("[data-tip]");
    const t = document.getElementById("viz-tip");
    if (!col) { t.hidden = true; return; }
    const [head, ...lines] = col.dataset.tip.split("|");
    t.innerHTML = `<b>${esc(head)}</b>${lines.map(l => `<div>${esc(l)}</div>`).join("")}`;
    t.hidden = false;
    t.style.left = `${Math.min(e.clientX + 14, innerWidth - t.offsetWidth - 8)}px`;
    t.style.top = `${e.clientY + 14}px`;
  }

  function mount(el) {
    root = el;
    el.innerHTML = `<div class="dash-head">
        <div><h2 class="page-title">Dashboard</h2>
          <div class="muted small">${esc(new Date().toLocaleDateString("sk", { weekday: "long", day: "numeric", month: "long" }))} · <span id="dash-updated">načítavam…</span></div></div>
        <form class="quick" id="dash-form">
          <input id="dash-prompt" placeholder="Nová úloha, napr. Napíš testy k parseru…" autocomplete="off" required>
          <button type="submit" class="primary">Spustiť</button>
        </form>
      </div>
      <div id="dash-body"></div>`;
    body = el.querySelector("#dash-body");
    el.querySelector("#dash-form").addEventListener("submit", async e => {
      e.preventDefault();
      const input = el.querySelector("#dash-prompt");
      const prompt = input.value.trim();
      if (!prompt) return;
      const r = await api("/api/tasks", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ prompt }) });
      if (r.ok) { input.value = ""; ticks = 0; refresh(); }
    });
    body.addEventListener("mousemove", onMove);
    body.addEventListener("mouseleave", () => { document.getElementById("viz-tip").hidden = true; });
  }

  function show(el) {
    if (root !== el) mount(el);
    ticks = 0;
    refresh();
    stop();
    timer = setInterval(refresh, 5000);
  }
  return { show, stop };
})();
