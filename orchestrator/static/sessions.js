// Stránka Relácie: prehľad relácií Claude Code na serveri alebo na inom počítači s Node
// agentom a pokračovanie v neaktívnych. Dáta sa čítajú z lokálnych súborov ~/.claude/projects
// daného počítača; nič neodchádza mimo LAN. Pokračovanie spúšťa na tom počítači
// `claude -p --resume <id>` v priečinku relácie, nová relácia `claude -p` v povolenom priečinku.
// Používa api(), esc(), fmtTime() a fmtDuration() z index.html.
const Sessions = (() => {
  let root = null;
  let timer = null;
  let filter = "all";            // all | active
  const open = new Set();         // rozbalené relácie
  const hist = new Map();         // id -> {messages} alebo {error}
  const jobs = new Map();         // id -> posledné pokračovanie z webu
  const drafts = new Map();       // id -> rozpísané zadanie
  const modes = new Map();        // id -> režim povolení
  let last = null;                // posledné dáta zoznamu
  const NODE_KEY = "orch-sess-node";
  let node = localStorage.getItem(NODE_KEY) || "";   // "" = server, inak id uzla
  let nodeList = [];              // spárované počítače (GET /api/nodes)
  let runs = [];                  // nové relácie na uzle
  let runDraft = { cwd: "", prompt: "", mode: "default" };
  const base = () => node ? `/api/nodes/${encodeURIComponent(node)}` : "/api";
  const where = () => node ? "na počítači" : "na serveri";

  const STATE = {
    active: ["pracuje", "good", "Claude Code práve pracuje (stav z registra procesov)"],
    open: ["otvorená", "", "Proces claude beží, ale relácia teraz nepracuje"],
    idle: ["neaktívna", "", "Žiadny zápis ani bežiaci proces"],
  };

  function fmtTokens(n) {
    if (n == null) return "–";
    if (n >= 1e6) return `${(n / 1e6).toFixed(n >= 1e7 ? 0 : 1).replace(".", ",")} M`;
    if (n >= 1e3) return `${(n / 1e3).toFixed(n >= 1e4 ? 0 : 1).replace(".", ",")} k`;
    return String(n);
  }
  function ago(iso) {
    if (!iso) return "";
    const ms = Date.now() - new Date(iso);
    return ms < 60000 ? "práve teraz" : `pred ${fmtDuration(ms).replace(/ \d+ s$/, "")}`;
  }
  function tokensCell(s) {
    const t = s.tokens;
    if (!t) return `<span class="muted">–</span>`;
    const title = `vstup ${t.input} · výstup ${t.output} · zápis do cache ${t.cache_creation} · čítanie z cache ${t.cache_read}` +
      (s.subagent_tokens ? ` · podagenti spolu ${s.subagent_tokens.total}` : "");
    return `<span title="${esc(title)}">${fmtTokens(t.input + t.output)} <span class="muted small">+ cache ${fmtTokens(t.cache_creation + t.cache_read)}</span></span>`;
  }

  const JOB = { running: ["beží", "warn"], done: ["hotovo", "good"], error: ["chyba", "bad"], stopped: ["zastavené", ""] };
  const text = t => `<div class="msg-text">${esc(t)}</div>`;

  function historyBlock(s) {
    const h = hist.get(s.id);
    if (!h) return `<p class="muted small">Načítavam históriu…</p>`;
    if (h.error) return `<p class="err small">História sa nedá načítať: ${esc(h.error)}</p>`;
    if (!h.messages.length) return `<p class="muted small">Relácia zatiaľ nemá správy.</p>`;
    return `<div class="sess-hist">${h.total > h.messages.length ? `<p class="muted small">… zobrazených posledných ${h.messages.length} z ${h.total} správ</p>` : ""}
      ${h.messages.map(m => `<div class="msg ${m.role}"><div class="msg-who">${m.role === "user" ? "Ty" : "Claude"}
        <span class="muted small">${esc(fmtTime(m.at))}</span></div>${m.text ? text(m.text) : ""}
        ${(m.tools || []).length ? `<div class="msg-tools muted small">${m.tools.map(esc).join("<br>")}</div>` : ""}</div>`).join("")}</div>`;
  }

  function jobBlock(s) {
    const j = jobs.get(s.id);
    if (!j) return "";
    const [label, cls] = JOB[j.status] || [j.status, ""];
    const items = j.items.map(i => i.type === "tool"
      ? `<div class="msg-tools muted small">${esc(i.text)}</div>` : text(i.text)).join("");
    return `<div class="sess-job">
      <div class="row gap"><b>Pokračovanie z webu</b><span class="pill ${cls}">${label}</span>
        <span class="muted small">${esc(fmtTime(new Date(j.started_at * 1000).toISOString()))}${j.cost_usd != null ? ` · API ekvivalent $${j.cost_usd.toFixed(3)}` : ""}</span>
        ${j.status === "running" ? `<button type="button" data-stop="${esc(s.id)}">Zastaviť</button>` : ""}</div>
      <div class="msg user"><div class="msg-who">Ty</div>${text(j.prompt)}</div>
      <div class="msg assistant"><div class="msg-who">Claude</div>${items || (j.status === "running" ? `<p class="muted small">Claude pracuje…</p>` : "")}</div>
      ${j.permission_denials.length ? `<p class="note warn small">Odmietnuté nástroje (nie sú povolené v nastaveniach Claude Code):<br>${j.permission_denials.map(esc).join("<br>")}</p>` : ""}
      ${j.error ? `<p class="note err small">${esc(j.error)}</p>` : ""}
      ${j.result_session_id && j.result_session_id !== s.id ? `<p class="muted small">Claude Code pokračoval pod novým ID relácie <code>${esc(j.result_session_id)}</code>.</p>` : ""}
    </div>`;
  }

  function resumeForm(s) {
    if (!last.resume_enabled) return `<p class="muted small">Pokračovanie z webu je vypnuté (<code>ORCH_CLAUDE_RESUME=0</code>).</p>`;
    const j = jobs.get(s.id);
    const title = s.title || s.first_prompt || s.project_name || "";
    if (!s.resumable) {
      const why = j && j.status === "running" ? "Relácia práve pracuje (pokračovanie z webu)."
        : s.process_running ? "Relácia je otvorená v Claude Code (terminál alebo appka). Písať do nej z webu sa dá, až keď ju tam zavrieš, aby do nej nezapisovali dva procesy naraz."
        : "Relácia práve pracuje. Písať do nej sa dá, keď bude neaktívna.";
      return `<p class="muted small">${why}</p>
        <form class="sess-resume" data-id="${esc(s.id)}" data-title="${esc(title)}" data-cwd="${esc(s.project_dir || "")}"><input type="hidden" name="prompt" value="">
          <input type="hidden" name="mode" value="default"><button type="submit">Otvoriť ako konverzáciu</button></form>`;
    }
    const mode = modes.get(s.id) || "default";
    return `<form class="sess-resume" data-id="${esc(s.id)}" data-title="${esc(title)}" data-cwd="${esc(s.project_dir || "")}">
      <textarea name="prompt" rows="3" placeholder="Správa pre túto reláciu (nepovinné – prázdne len otvorí konverzáciu)…">${esc(drafts.get(s.id) || "")}</textarea>
      <div class="row gap">
        <label class="small">Povolenia
          <select name="mode">
            <option value="default" ${mode === "default" ? "selected" : ""}>podľa nastavení Claude Code</option>
            <option value="acceptEdits" ${mode === "acceptEdits" ? "selected" : ""}>aj úpravy súborov bez pýtania</option>
          </select></label>
        <button type="submit" class="primary">Pokračovať v konverzácii</button>
      </div>
      <p class="muted small">Otvorí trvalú konverzáciu naviazanú na túto reláciu. Každá správa spustí ${where()}
        <code>claude -p --resume</code> v priečinku <code>${esc(s.project_dir || "?")}</code>, relácia si pamätá všetko doterajšie
        a jednoduchšie časti práce môže zadať lacnejším modelom (pravidlá v Nastaveniach).
        Nástroje, ktoré nemáš povolené v nastaveniach Claude Code, sa odmietnu (nikto sa nemá koho opýtať).</p>
    </form>`;
  }

  function row(s) {
    const [label, cls, hint] = STATE[s.state] || [s.state, "", ""];
    const heading = s.title || s.first_prompt || "(bez zadania)";
    const isOpen = open.has(s.id);
    const details = isOpen ? `<tr class="sess-detail"><td colspan="5"><dl class="kv">
        ${s.title && s.first_prompt ? `<dt>Prvé zadanie</dt><dd>${esc(s.first_prompt)}</dd>` : ""}
        ${s.last_prompt && s.last_prompt !== s.first_prompt ? `<dt>Posledné zadanie</dt><dd>${esc(s.last_prompt)}</dd>` : ""}
        <dt>Priečinok</dt><dd><code>${esc(s.project_dir || "?")}</code></dd>
        ${s.git_branch ? `<dt>Vetva</dt><dd>${esc(s.git_branch)}</dd>` : ""}
        <dt>Začiatok</dt><dd>${s.started_at ? esc(new Date(s.started_at).toLocaleString("sk")) : "?"}</dd>
        <dt>Správy</dt><dd>${s.prompts} zadaní · ${s.assistant_messages} odpovedí</dd>
        ${s.models.length ? `<dt>Modely</dt><dd>${s.models.map(esc).join(", ")}</dd>` : ""}
        ${s.tokens ? `<dt>Tokeny</dt><dd>vstup ${s.tokens.input} · výstup ${s.tokens.output} · cache zápis ${s.tokens.cache_creation} · cache čítanie ${s.tokens.cache_read}</dd>` : ""}
        ${s.subagent_tokens ? `<dt>Podagenti</dt><dd>${s.subagent_tokens.total} tokenov spolu</dd>` : ""}
        <dt>ID relácie</dt><dd><code>${esc(s.id)}</code>${s.claude_version ? ` · Claude Code ${esc(s.claude_version)}` : ""}</dd>
      </dl>
      <h3 class="small">História</h3>${historyBlock(s)}${jobBlock(s)}${resumeForm(s)}</td></tr>` : "";
    return `<tr class="sess" data-id="${esc(s.id)}">
        <td><span class="pill ${cls}" title="${esc(hint)}">${label}</span></td>
        <td><b title="${esc(s.project_dir || "")}">${esc(s.project_name || "?")}</b>${s.git_branch ? `<div class="muted small">${esc(s.git_branch)}</div>` : ""}</td>
        <td class="sess-title">${esc(heading)}</td>
        <td title="${esc(new Date(s.last_activity).toLocaleString("sk"))}">${esc(ago(s.last_activity))}<div class="muted small">${esc(fmtTime(s.last_activity))}</div></td>
        <td>${tokensCell(s)}</td>
      </tr>${details}`;
  }

  function nodePicker() {
    if (!nodeList.length) return "";
    const chip = (id, label, extra = "") => `<label class="chk"><input type="radio" name="sess-node" value="${esc(id)}" ${node === id ? "checked" : ""}> ${label}${extra}</label>`;
    return `<div class="row gap sess-nodes"><span class="muted small">Počítač:</span>${chip("", "server")}
      ${nodeList.map(n => chip(n.id, esc(n.hostname), n.live && n.live.online ? "" : ` <span class="muted small">(offline)</span>`)).join("")}</div>`;
  }

  function runJob(j) {
    const [label, cls] = JOB[j.status] || [j.status, ""];
    const items = j.items.map(i => i.type === "tool" ? `<div class="msg-tools muted small">${esc(i.text)}</div>` : text(i.text)).join("");
    return `<div class="sess-job">
      <div class="row gap"><b>${esc(j.cwd)}</b><span class="pill ${cls}">${label}</span>
        <span class="muted small">${esc(fmtTime(new Date(j.started_at * 1000).toISOString()))}</span>
        ${j.status === "running" ? `<button type="button" data-stop-run="${esc(j.key)}">Zastaviť</button>` : ""}</div>
      <div class="msg user"><div class="msg-who">Ty</div>${text(j.prompt)}</div>
      <div class="msg assistant"><div class="msg-who">Claude</div>${items || (j.status === "running" ? `<p class="muted small">Claude pracuje…</p>` : "")}</div>
      ${j.permission_denials.length ? `<p class="note warn small">Odmietnuté nástroje:<br>${j.permission_denials.map(esc).join("<br>")}</p>` : ""}
      ${j.error ? `<p class="note err small">${esc(j.error)}</p>` : ""}
      ${j.result_session_id ? `<p class="muted small">Relácia <code>${esc(j.result_session_id)}</code> – nájdeš ju v zozname nižšie a môžeš v nej pokračovať.</p>` : ""}
    </div>`;
  }

  function newRunPanel(d) {
    const n = d.node || {};
    const dirs = n.workdirs || [];
    const known = [...new Set(d.sessions.map(s => s.project_dir).filter(Boolean))];
    const form = !dirs.length
      ? `<p class="muted small">Nové relácie sú na tomto počítači vypnuté (<code>ORCH_NODE_WORKDIRS=-</code>).</p>`
      : `<form class="sess-new">
          <label class="small">Priečinok <input name="cwd" list="sess-dirs" required value="${esc(runDraft.cwd || dirs[0])}" spellcheck="false"></label>
          <datalist id="sess-dirs">${[...dirs, ...known].map(x => `<option value="${esc(x)}">`).join("")}</datalist>
          <textarea name="prompt" rows="3" placeholder="Zadanie pre novú reláciu Claude Code…" required>${esc(runDraft.prompt)}</textarea>
          <div class="row gap">
            <label class="small">Povolenia
              <select name="mode">
                <option value="default" ${runDraft.mode === "default" ? "selected" : ""}>podľa nastavení Claude Code</option>
                <option value="acceptEdits" ${runDraft.mode === "acceptEdits" ? "selected" : ""}>aj úpravy súborov bez pýtania</option>
              </select></label>
            <button type="submit" class="primary" ${n.online ? "" : "disabled"}>Začať konverzáciu</button>
          </div>
          <p class="muted small">Otvorí trvalú konverzáciu: prvá správa spustí na ${esc(n.hostname || "počítači")} <code>claude -p</code> v zvolenom priečinku, ďalšie v nej pokračujú. Povolené sú len priečinky
            ${dirs.map(x => `<code>${esc(x)}</code>`).join(", ")} a ich podpriečinky.</p>
        </form>`;
    return `<div class="panel"><h2>Nová relácia na ${esc(n.hostname || "počítači")}</h2>${form}${runs.map(runJob).join("")}</div>`;
  }

  function render(d) {
    last = d;
    // nepremazávať formulár, do ktorého práve píšeš
    const a = document.activeElement;
    if (a && root.contains(a) && (a.tagName === "TEXTAREA" || a.tagName === "SELECT" || a.tagName === "INPUT" && a.type === "text")) return;
    const head = nodePicker();
    const host = node ? (d.node && d.node.hostname) || "počítači" : "serveri";
    if (node && d.offline) {
      root.innerHTML = `${head}<div class="panel"><h2>Relácie Claude Code na ${esc(host)}</h2>
        <p class="muted">Node agent sa na tomto počítači zatiaľ neozval. Skontroluj, či beží (Nastavenia &gt; Počítače v LAN).</p></div>`;
      return;
    }
    if (d.disabled) {
      root.innerHTML = `${head}<p class="muted">Prehľad relácií je vypnutý (<code>ORCH_CLAUDE_SESSIONS=0</code>).</p>`;
      return;
    }
    if (!d.available) {
      root.innerHTML = `${head}<p class="muted">Priečinok <code>${esc(d.root)}</code> ${where()} neexistuje. Claude Code tu ešte nebežal,
        alebo nastav <code>ORCH_CLAUDE_PROJECTS_DIR</code>.</p>${node ? newRunPanel(d) : ""}`;
      return;
    }
    const list = filter === "active" ? d.sessions.filter(s => s.state !== "idle") : d.sessions;
    const nActive = d.sessions.filter(s => s.state === "active").length;
    const offline = node && d.node && !d.node.online;
    root.innerHTML = `${head}${node ? newRunPanel(d) : ""}<div class="panel">
      <h2>Relácie Claude Code na ${esc(host)}
        <span class="pill ${nActive ? "good" : ""}">${nActive} pracuje</span>${offline ? ` <span class="pill bad">offline</span>` : ""}</h2>
      <p class="muted small">Čítané len ${where()} z <code>${esc(d.root)}</code> · zobrazených ${d.sessions.length} z ${d.total} ·
        „pracuje“ = Claude Code hlási, že práve pracuje (bez registra: zápis za posledných ${Math.round(d.active_seconds / 60 * 10) / 10} min). Kliknutím na riadok zobrazíš detail.</p>
      <div class="row gap">
        <label class="chk"><input type="radio" name="sess-filter" value="all" ${filter === "all" ? "checked" : ""}> všetky</label>
        <label class="chk"><input type="radio" name="sess-filter" value="active" ${filter === "active" ? "checked" : ""}> len bežiace</label>
      </div>
      ${list.length ? `<table class="agents sessions"><thead><tr><th>Stav</th><th>Projekt</th><th>Názov / prvé zadanie</th><th>Posledná aktivita</th><th>Tokeny</th></tr></thead>
        <tbody>${list.map(row).join("")}</tbody></table>` : `<p class="muted">Žiadne relácie.</p>`}
    </div>`;
  }

  async function loadHistory(id) {
    try {
      const r = await api(`${base()}/claude-sessions/${encodeURIComponent(id)}/history?limit=40`);
      const d = await r.json();
      hist.set(id, r.ok ? d : { error: d.detail || `HTTP ${r.status}` });
    } catch (e) { hist.set(id, { error: e.message }); }
  }
  async function loadJob(id) {
    try {
      const r = await api(`${base()}/claude-sessions/${encodeURIComponent(id)}/resume`);
      if (!r.ok) return;
      const { job } = await r.json();
      const prev = jobs.get(id);
      if (job) jobs.set(id, job); else jobs.delete(id);
      // po skončení pokračovania načítaj históriu znova (odpoveď je už v súbore relácie)
      if (prev && prev.status === "running" && job && job.status !== "running") await loadHistory(id);
    } catch (e) { /* skúsi sa pri ďalšom obnovení */ }
  }

  function scrollToFocus() {
    if (!focusSid || !root) return;
    const tr = [...root.querySelectorAll("tr.sess")].find(x => x.dataset.id === focusSid);
    if (tr) { tr.scrollIntoView({ block: "start", behavior: "smooth" }); tr.classList.add("flash"); setTimeout(() => tr.classList.remove("flash"), 1600); }
    focusSid = null;
  }

  async function refresh() {
    if (!root || root.hidden) return stop();
    try {
      nodeList = await api("/api/nodes").then(x => x.ok ? x.json() : []).then(l => l.filter(n => n.paired)).catch(() => nodeList);
      if (node && !nodeList.some(n => n.id === node)) { node = ""; localStorage.removeItem(NODE_KEY); }
      const r = await api(`${base()}/claude-sessions?limit=100`);
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      const d = await r.json();
      if (node) runs = await api(`${base()}/runs`).then(x => x.ok ? x.json() : { jobs: runs }).then(x => x.jobs).catch(() => runs);
      await Promise.all([...open].map(id => {
        const s = d.sessions.find(x => x.id === id);
        const need = [];
        if (!hist.has(id)) need.push(loadHistory(id));
        if (jobs.has(id) || (s && s.resume_status)) need.push(loadJob(id));
        return Promise.all(need);
      }));
      render(d);
      scrollToFocus();
    } catch (e) {
      if (e.message !== "unauthorized") root.innerHTML = `<p class="err">Relácie sa nepodarilo načítať: ${esc(e.message)}</p>`;
    }
    schedule();
  }
  // počas bežiaceho pokračovania obnovuj častejšie
  function schedule() {
    clearTimeout(timer);
    if (!root || root.hidden) return;
    const fast = [...jobs.values(), ...(node ? runs : [])].some(j => j.status === "running");
    timer = setTimeout(refresh, fast ? 1500 : 5000);
  }
  function stop() { clearTimeout(timer); timer = null; }

  // Pokračovanie relácie aj nová relácia sa otvárajú ako trvalá konverzácia (stránka Konverzácie).
  async function openConversation(form, session, message, mode, title) {
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    try {
      const r = await api("/api/conversations", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session, message, permission_mode: mode, title }),
      });
      const d = await r.json();
      if (!r.ok) { alertBox(form, d.detail || `HTTP ${r.status}`); btn.disabled = false; return false; }
      location.hash = `#/konverzacie/${encodeURIComponent(d.id)}`;
      return true;
    } catch (e) { alertBox(form, e.message); btn.disabled = false; return false; }
  }
  async function submit(form) {
    const id = form.dataset.id;
    const prompt = form.prompt.value.trim();
    if (await openConversation(form, { node: node || "server", sid: id, cwd: form.dataset.cwd || null }, prompt, form.mode.value, form.dataset.title)) drafts.delete(id);
  }
  async function submitRun(form) {
    const cwd = form.cwd.value.trim(), prompt = form.prompt.value.trim();
    if (!cwd || !prompt) return;
    if (await openConversation(form, { node, cwd }, prompt, form.mode.value, prompt.split("\n")[0].slice(0, 80)))
      runDraft = { cwd, prompt: "", mode: form.mode.value };
  }
  function alertBox(form, msg) {
    let p = form.querySelector(".err");
    if (!p) { p = document.createElement("p"); p.className = "err small"; form.append(p); }
    p.textContent = msg;
  }

  // focus = {node, sid} z odkazu #/relacie/<server|id uzla>/<id relácie> (napr. z Úloh)
  let focusSid = null;
  function show(el, focus) {
    if (focus) {
      const n = focus.node === "server" ? "" : focus.node;
      if (n !== node) { open.clear(); hist.clear(); jobs.clear(); runs = []; }
      node = n;
      n ? localStorage.setItem(NODE_KEY, n) : localStorage.removeItem(NODE_KEY);
      filter = "all";
      if (focus.sid) { open.add(focus.sid); hist.delete(focus.sid); focusSid = focus.sid; }
    }
    if (root !== el) {
      root = el;
      el.addEventListener("click", async e => {
        const stopBtn = e.target.closest("button[data-stop]");
        if (stopBtn) {
          stopBtn.disabled = true;
          await api(`${base()}/claude-sessions/${encodeURIComponent(stopBtn.dataset.stop)}/resume/stop`, { method: "POST" }).catch(() => {});
          return refresh();
        }
        const stopRun = e.target.closest("button[data-stop-run]");
        if (stopRun) {
          stopRun.disabled = true;
          await api(`${base()}/runs/${encodeURIComponent(stopRun.dataset.stopRun)}/stop`, { method: "POST" }).catch(() => {});
          return refresh();
        }
        const tr = e.target.closest("tr.sess");
        if (!tr) return;
        const id = tr.dataset.id;
        if (open.has(id)) open.delete(id);
        else { open.add(id); hist.delete(id); }
        refresh();
      });
      el.addEventListener("submit", e => {
        const form = e.target.closest("form.sess-resume");
        if (form) { e.preventDefault(); submit(form); }
        const nf = e.target.closest("form.sess-new");
        if (nf) { e.preventDefault(); submitRun(nf); }
      });
      el.addEventListener("input", e => {
        const form = e.target.closest("form.sess-resume");
        if (form && e.target.name === "prompt") drafts.set(form.dataset.id, e.target.value);
        const nf = e.target.closest("form.sess-new");
        if (nf && e.target.name in runDraft) runDraft[e.target.name] = e.target.value;
      });
      el.addEventListener("change", e => {
        if (e.target.name === "sess-filter") { filter = e.target.value; refresh(); }
        if (e.target.name === "sess-node") {
          node = e.target.value;
          node ? localStorage.setItem(NODE_KEY, node) : localStorage.removeItem(NODE_KEY);
          open.clear(); hist.clear(); jobs.clear(); runs = [];
          return refresh();
        }
        const nf = e.target.closest("form.sess-new");
        if (nf && e.target.name === "mode") runDraft.mode = e.target.value;
        const form = e.target.closest("form.sess-resume");
        if (form && e.target.name === "mode") modes.set(form.dataset.id, e.target.value);
      });
      // po opustení poľa doplň obnovenie, ktoré sa kvôli písaniu preskočilo
      el.addEventListener("focusout", () => setTimeout(() => {
        const a = document.activeElement;
        if (last && !(a && el.contains(a) && (a.tagName === "TEXTAREA" || a.tagName === "SELECT" || a.tagName === "INPUT" && a.type === "text"))) render(last);
      }, 0));
    }
    stop();
    refresh();
  }
  return { show, stop };
})();
