// Stránka Relácie: prehľad relácií Claude Code na serveri (len na čítanie).
// Dáta číta server z lokálnych súborov ~/.claude/projects; nič neodchádza mimo LAN.
// Používa api(), esc(), fmtTime() a fmtDuration() z index.html.
const Sessions = (() => {
  let root = null;
  let timer = null;
  let filter = "all";            // all | active
  const open = new Set();         // rozbalené relácie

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
      </dl></td></tr>` : "";
    return `<tr class="sess" data-id="${esc(s.id)}">
        <td><span class="pill ${cls}" title="${esc(hint)}">${label}</span></td>
        <td><b title="${esc(s.project_dir || "")}">${esc(s.project_name || "?")}</b>${s.git_branch ? `<div class="muted small">${esc(s.git_branch)}</div>` : ""}</td>
        <td class="sess-title">${esc(heading)}</td>
        <td title="${esc(new Date(s.last_activity).toLocaleString("sk"))}">${esc(ago(s.last_activity))}<div class="muted small">${esc(fmtTime(s.last_activity))}</div></td>
        <td>${tokensCell(s)}</td>
      </tr>${details}`;
  }

  function render(d) {
    if (d.disabled) {
      root.innerHTML = `<p class="muted">Prehľad relácií je vypnutý (<code>ORCH_CLAUDE_SESSIONS=0</code>).</p>`;
      return;
    }
    if (!d.available) {
      root.innerHTML = `<p class="muted">Priečinok <code>${esc(d.root)}</code> na serveri neexistuje. Claude Code tu ešte nebežal,
        alebo nastav <code>ORCH_CLAUDE_PROJECTS_DIR</code> v <code>.env</code>.</p>`;
      return;
    }
    const list = filter === "active" ? d.sessions.filter(s => s.state !== "idle") : d.sessions;
    const nActive = d.sessions.filter(s => s.state === "active").length;
    root.innerHTML = `<div class="panel">
      <h2>Relácie Claude Code na serveri
        <span class="pill ${nActive ? "good" : ""}">${nActive} pracuje</span></h2>
      <p class="muted small">Čítané len na serveri z <code>${esc(d.root)}</code> · zobrazených ${d.sessions.length} z ${d.total} ·
        „pracuje“ = Claude Code hlási, že práve pracuje (bez registra: zápis za posledných ${Math.round(d.active_seconds / 60 * 10) / 10} min). Kliknutím na riadok zobrazíš detail.</p>
      <div class="row gap">
        <label class="chk"><input type="radio" name="sess-filter" value="all" ${filter === "all" ? "checked" : ""}> všetky</label>
        <label class="chk"><input type="radio" name="sess-filter" value="active" ${filter === "active" ? "checked" : ""}> len bežiace</label>
      </div>
      ${list.length ? `<table class="agents sessions"><thead><tr><th>Stav</th><th>Projekt</th><th>Názov / prvé zadanie</th><th>Posledná aktivita</th><th>Tokeny</th></tr></thead>
        <tbody>${list.map(row).join("")}</tbody></table>` : `<p class="muted">Žiadne relácie.</p>`}
    </div>`;
  }

  async function refresh() {
    if (!root || root.hidden) return stop();
    try {
      const r = await api("/api/claude-sessions?limit=100");
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      render(await r.json());
    } catch (e) {
      if (e.message !== "unauthorized") root.innerHTML = `<p class="err">Relácie sa nepodarilo načítať: ${esc(e.message)}</p>`;
    }
  }
  function stop() { clearInterval(timer); timer = null; }

  function show(el) {
    if (root !== el) {
      root = el;
      el.addEventListener("click", e => {
        const tr = e.target.closest("tr.sess");
        if (!tr) return;
        open.has(tr.dataset.id) ? open.delete(tr.dataset.id) : open.add(tr.dataset.id);
        refresh();
      });
      el.addEventListener("change", e => {
        if (e.target.name === "sess-filter") { filter = e.target.value; refresh(); }
      });
    }
    refresh();
    stop();
    timer = setInterval(refresh, 5000);
  }
  return { show, stop };
})();
