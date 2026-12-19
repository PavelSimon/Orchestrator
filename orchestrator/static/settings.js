// Stránka Nastavenia. Používa api() a esc() z index.html.
// Hodnoty sa ukladajú do databázy servera a prekrývajú .env; tajomstvá (API kľúče)
// sa dajú len zapísať alebo zmazať, server ich späť nikdy nepošle.
const Settings = (() => {
  let root = null;
  let data = null;        // odpoveď GET /api/settings
  let cli = [];           // odpoveď GET /api/cli
  let hosts = [];         // rozpracovaný zoznam Ollama hostov
  const probes = {};      // url -> výsledok /api/ollama/probe
  const notes = {};       // sekcia -> {text, kind}
  let nodes = [];         // odpoveď GET /api/nodes
  let enrolled = null;    // {hostname, token} – token sa ukáže len raz

  const MODELS = ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"];
  const SRC = { web: "uložené z webu", env: "z .env", default: "predvolené" };
  const SECRET_LABEL = { anthropic_api_key: "Anthropic API kľúč", groq_api_key: "Groq API kľúč", gemini_api_key: "Gemini API kľúč" };

  async function json(r) {
    const body = await r.json().catch(() => ({}));
    if (!r.ok) {
      const d = body.detail;
      const msg = typeof d === "string" ? d : d?.message || (Array.isArray(d) ? d.map(x => x.msg).join("; ") : `HTTP ${r.status}`);
      const err = new Error(msg); err.detail = d; throw err;
    }
    return body;
  }
  const put = (path, body) => api(path, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then(json);

  function note(section, text, kind = "ok") { notes[section] = { text, kind }; render(); }
  const noteHtml = s => notes[s] ? `<div class="note ${notes[s].kind}">${esc(notes[s].text)}</div>` : "";
  const src = key => {
    const s = data.sources[key];
    const reset = s === "web" ? ` <button class="link" data-action="reset" data-key="${key}">vrátiť na .env</button>` : "";
    return `<span class="src src-${s}">${SRC[s] || s}</span>${reset}`;
  };

  async function load() {
    [data, cli, nodes] = await Promise.all([api("/api/settings").then(json), api("/api/cli").then(json),
      api("/api/nodes").then(json).catch(() => [])]);
    hosts = structuredClone(data.values.ollama_hosts);
  }

  // --- sekcie ------------------------------------------------------------

  function cliCard(t) {
    // Jeden odznak podľa stavu: chýba / poškodené / prihlásené / neprihlásené / nainštalované.
    const STATE = {
      missing: ["nenainštalované", "bad"], broken: ["nedá sa spustiť", "bad"],
      logged_in: ["prihlásené", "good"], logged_out: ["neprihlásené", "bad"], unknown: ["nainštalované", ""],
    };
    const [stLabel, stCls] = STATE[t.state] || STATE.unknown;
    const a = t.auth || {};
    const facts = [
      t.version && `verzia ${esc(t.version)}`,
      a.authMethod && a.authMethod !== "none" && `spôsob: ${esc(a.authMethod)}`,
      a.subscriptionType && `predplatné: ${esc(a.subscriptionType)}`,
      a.loginExpiresAt && `platí do ${esc(new Date(a.loginExpiresAt).toLocaleString("sk"))}`,
    ].filter(Boolean).join(" · ");
    const needsInstall = t.state === "missing" || t.state === "broken";
    const actions = needsInstall
      ? `<button data-action="install" data-tool="${esc(t.name)}" ${t.install_command ? "" : "disabled"}>
           ${t.state === "broken" ? "Preinštalovať" : "Nainštalovať"} – otvoriť Terminál na serveri</button>`
      : `<button data-action="login" data-tool="${esc(t.name)}">${t.logged_in ? "Prihlásiť znova" : "Prihlásiť"} – otvoriť Terminál na serveri</button>`;
    const hint = needsInstall
      ? (t.install_command ? `Spustí <code>${esc(t.install_command)}</code>.` : "")
      : `Spustí <code>${esc(t.login_command)}</code>. ${esc(t.login_hint)}`;
    return `<div class="card">
      <div class="row card-head"><b>${esc(t.label)}</b> <span class="pill ${stCls}">${stLabel}</span></div>
      ${facts ? `<div class="muted">${facts}</div>` : ""}
      ${t.detail ? `<div class="${t.state === "broken" ? "note err" : "muted"}">${esc(t.detail)}</div>` : ""}
      ${t.error ? `<details class="small"><summary class="muted">Podrobnosti chyby</summary><pre class="errlog">${esc(t.error)}</pre></details>` : ""}
      <div class="card-actions">${actions}
        <button class="ghost" data-action="cli-refresh" data-tool="${esc(t.name)}">Skontrolovať</button></div>
      ${hint ? `<div class="muted small">${hint}</div>` : ""}
      ${noteHtml("cli-" + t.name)}
    </div>`;
  }

  function sectionCli() {
    const host = esc(data.server.hostname);
    return `<section class="panel" id="s-cli">
      <h2>Prihlásenie predplatného</h2>
      <p class="muted">CLI nástroje bežia na serveri <b>${host}</b> pod tvojím účtom. Tlačidlo otvorí okno Terminálu
      <b>priamo na serveri</b> (treba byť pri ňom alebo cez Zdieľanie obrazovky) a prihlásenie prebehne v oficiálnom CLI.
      Orchestrátor prihlasovacie údaje ani tokeny nevidí a neukladá. Bez prístupu k obrazovke servera spusti príkaz cez SSH.</p>
      <div class="cards">${cli.map(cliCard).join("")}</div>
    </section>`;
  }

  function sectionClaude() {
    const v = data.values;
    const opt = (val, label) => `<option value="${val}" ${v.claude_backend === val ? "selected" : ""}>${label}</option>`;
    return `<section class="panel" id="s-claude">
      <h2>Claude</h2>
      <label>Spôsob volania ${src("claude_backend")}
        <select name="claude_backend">
          ${opt("cli", "Predplatné – prihlásené claude CLI")}
          ${opt("api", "Claude API – API kľúč")}
          ${opt("off", "Vypnuté")}
        </select></label>
      <label>Model ${src("claude_model")}
        <input name="claude_model" list="claude-models" value="${esc(v.claude_model)}"></label>
      <datalist id="claude-models">${MODELS.map(m => `<option value="${m}">`).join("")}</datalist>
      <label>Časový limit volania (s) ${src("claude_timeout")}
        <input name="claude_timeout" type="number" min="10" max="7200" value="${v.claude_timeout}"></label>
      ${v.claude_backend === "api" ? secretRow("anthropic_api_key") : ""}
      <div class="row gap"><button data-action="save" data-keys="claude_backend,claude_model,claude_timeout">Uložiť</button>
      <span class="muted">Plánovač teraz: ${esc(data.planner)}</span></div>
      ${noteHtml("s-claude")}
    </section>`;
  }

  function secretRow(name) {
    const st = data.secrets[name];
    const state = st === "web" ? "nastavený (z webu)" : st === "env" ? "nastavený (z .env)" : "nenastavený";
    return `<div class="secret">
      <label>${SECRET_LABEL[name]} <span class="src">${state}</span>
        <input type="password" autocomplete="off" data-secret="${name}" placeholder="${st ? "zadaj nový na zmenu" : "vlož kľúč"}"></label>
      <div class="row gap">
        <button data-action="secret-save" data-secret="${name}">Uložiť kľúč</button>
        ${st === "web" ? `<button class="ghost" data-action="secret-clear" data-secret="${name}">Zmazať</button>` : ""}
      </div>
      ${noteHtml("secret-" + name)}
    </div>`;
  }

  function hostCard(h, i) {
    const p = probes[h.url];
    const auto = h.models === "auto";
    let models = "";
    if (p && !p.ok) models = `<div class="note err">Nedostupné: ${esc(p.error)}</div>`;
    else if (p) {
      const chosen = new Set(auto ? [] : h.models);
      models = `<div class="muted small">Ollama ${esc(p.version || "")} · ${p.models.length} modelov</div>
        <div class="models">${p.models.map(m => {
          const flag = m.cloud ? " ☁ cloud" : m.embedding ? " (embedding)" : "";
          const usable = !m.embedding && (!m.cloud || data.values.ollama_allow_cloud);
          const checked = auto ? usable : chosen.has(m.name);
          return `<label class="chk ${usable ? "" : "dim"}"><input type="checkbox" data-action="host-model" data-i="${i}"
            data-model="${esc(m.name)}" ${checked ? "checked" : ""} ${auto || !usable ? "disabled" : ""}>
            ${esc(m.name)} <span class="muted">${esc(m.parameter_size || "")}${flag}</span></label>`;
        }).join("")}</div>`;
    }
    return `<div class="card">
      <div class="row"><code>${esc(h.url)}</code>
        <label class="chk"><input type="checkbox" data-action="host-enabled" data-i="${i}" ${h.enabled ? "checked" : ""}> zapnutý</label></div>
      <div class="row gap">
        <label class="chk"><input type="radio" name="mode-${i}" data-action="host-mode" data-i="${i}" value="auto" ${auto ? "checked" : ""}> všetky lokálne modely (auto)</label>
        <label class="chk"><input type="radio" name="mode-${i}" data-action="host-mode" data-i="${i}" value="list" ${auto ? "" : "checked"}> len vybrané</label>
      </div>
      ${!auto && !p ? `<div class="muted small">Vybrané: ${esc(h.models.join(", ") || "žiadne")} – klikni Otestovať pre výber.</div>` : ""}
      ${models}
      <div class="row gap"><button class="ghost" data-action="host-probe" data-i="${i}">Otestovať</button>
        <button class="ghost danger" data-action="host-remove" data-i="${i}">Odstrániť</button></div>
    </div>`;
  }

  function sectionOllama() {
    const dirty = JSON.stringify(hosts) !== JSON.stringify(data.values.ollama_hosts);
    return `<section class="panel" id="s-ollama">
      <h2>Lokálne modely (Ollama) ${src("ollama_hosts")}</h2>
      <p class="muted">Stroje v LAN s Ollamou. Server ich volá priamo cez HTTP, dáta neopustia sieť.</p>
      <div class="cards">${hosts.map(hostCard).join("") || `<p class="muted">Zatiaľ žiadny host.</p>`}</div>
      <div class="row gap">
        <input id="new-host" placeholder="http://stroj.local:11434" size="32">
        <button class="ghost" data-action="host-add">Pridať host</button>
      </div>
      <label class="chk"><input type="checkbox" name="ollama_allow_cloud" ${data.values.ollama_allow_cloud ? "checked" : ""}>
        Povoliť cloud modely Ollamy (":cloud" posielajú zadania na ollama.com) ${src("ollama_allow_cloud")}</label>
      <div class="row gap"><button data-action="save-ollama">Uložiť${dirty ? " *" : ""}</button>
        ${dirty ? `<button class="ghost" data-action="host-undo">Zahodiť zmeny</button>` : ""}</div>
      ${noteHtml("s-ollama")}
    </section>`;
  }

  function sectionAgents() {
    const rows = data.agents.map(a => `<tr>
      <td><label class="chk"><input type="checkbox" data-action="agent-toggle" data-name="${esc(a.name)}"
        ${a.enabled ? "checked" : ""} ${data.fixed || a.kind === "mock" ? "disabled" : ""}> <b>${esc(a.name)}</b></label></td>
      <td>${esc(a.kind)}</td><td>${esc(a.model || "–")}</td><td>${esc(a.node)}</td>
      <td class="muted small">${esc(a.capabilities.join(", "))}</td></tr>`).join("");
    return `<section class="panel" id="s-agents">
      <h2>Agenti ${src("disabled_agents")}</h2>
      <p class="muted">Agentov skladá orchestrátor z nastavení Claude a Ollamy. Vypnutému agentovi plánovač nič nepridelí.
      Keď nie je zapnutý žiadny, použijú sa testovací agenti mock.</p>
      <table class="agents"><thead><tr><th>Agent</th><th>Druh</th><th>Model</th><th>Uzol</th><th>Schopnosti</th></tr></thead>
      <tbody>${rows}</tbody></table>
      ${noteHtml("s-agents")}
    </section>`;
  }

  function sectionProviders() {
    return `<section class="panel" id="s-providers">
      <h2>Ďalší provideri</h2>
      <p class="muted">Codex a Gemini CLI sa prihlasujú v sekcii Prihlásenie predplatného. Adaptéry pre Codex, Gemini a Groq
      v orchestrátore ešte nie sú, kľúče sa zatiaľ len bezpečne uložia (do databázy servera, nie do gitu).</p>
      ${secretRow("groq_api_key")}
      ${secretRow("gemini_api_key")}
    </section>`;
  }

  function sectionRouting() {
    const v = data.values;
    const extra = new Set(v.claude_extra_models);
    const models = [...new Set([...MODELS, ...v.claude_extra_models])].filter(m => m !== v.claude_model);
    const codex = cli.find(t => t.name === "codex");
    const codexState = !codex ? "" : codex.state === "missing" ? "Codex CLI nie je na serveri nainštalované."
      : codex.logged_in === false ? "Codex CLI nie je prihlásené (sekcia Prihlásenie predplatného)." : "";
    const excluded = new Set(v.routing_excluded_agents);
    const execs = data.agents.filter(a => a.enabled && a.kind !== "mock" || excluded.has(a.name));
    return `<section class="panel" id="s-routing">
      <h2>Konverzácie a smerovanie</h2>
      <p class="muted">V konverzáciách robí Claude orchestrátora: pri každej správe rozhodne, či odpovie sám, alebo prácu zadá
        lacnejšiemu vykonávateľovi. Pravidlá nižšie dostane pri každej správe, zmena platí hneď, aj v starších konverzáciách.
        ${v.claude_backend !== "cli" ? `<br><b>Claude nie je nastavený na predplatné (CLI)</b> – bez neho konverzácie všetko posielajú na prvý lokálny model a nepamätajú si viac než pár posledných správ.` : ""}</p>
      <label>Model orchestrátora ${src("conv_model")}
        <input name="conv_model" list="claude-models" value="${esc(v.conv_model)}" placeholder="prázdne = ${esc(v.claude_model)} (sekcia Claude)"></label>
      <div><b>Slabšie modely Claude ako vykonávatelia</b> ${src("claude_extra_models")}
        <div class="muted small">Pobežia tým istým spôsobom ako hlavný Claude (predplatné alebo API), ako agenti <code>claude:…</code>.</div>
        ${models.map(m => `<label class="chk"><input type="checkbox" data-extra-model="${esc(m)}" ${extra.has(m) ? "checked" : ""}> ${esc(m)}</label>`).join("")}</div>
      <div><label class="chk"><input type="checkbox" name="codex_enabled" ${v.codex_enabled ? "checked" : ""}> Codex CLI ako vykonávateľ ${src("codex_enabled")}</label>
        ${codexState ? `<div class="note warn small">${esc(codexState)}</div>` : ""}
        <label>Model Codexu ${src("codex_model")}<input name="codex_model" value="${esc(v.codex_model)}" placeholder="prázdne = predvolený v Codex CLI"></label></div>
      <label class="chk"><input type="checkbox" name="routing_delegate" ${v.routing_delegate ? "checked" : ""}> Povoliť delegovanie ${src("routing_delegate")}</label>
      <label class="chk"><input type="checkbox" name="routing_summarize" ${v.routing_summarize ? "checked" : ""}> Orchestrátor skontroluje a zhrnie výsledky ${src("routing_summarize")}</label>
      <div class="muted small">Bez zhrnutia uvidíš výstup vykonávateľa priamo (lacnejšie), orchestrátor ho dostane pri ďalšej správe.</div>
      <label>Najviac táskov v jednom ťahu ${src("routing_max_tasks")}
        <input name="routing_max_tasks" type="number" min="1" max="8" value="${v.routing_max_tasks}"></label>
      <label>Pravidlá smerovania ${src("routing_rules")}
        <textarea name="routing_rules" rows="9" class="rules">${esc(v.routing_rules)}</textarea></label>
      <div><b>Vykonávatelia v konverzáciách</b> ${src("routing_excluded_agents")}
        <div class="muted small">Odškrtnutým orchestrátor v konverzáciách nič nezadá (plánovač Úloh ich používa ďalej). Model, na ktorom beží orchestrátor, sa nedeleguje.</div>
        ${execs.map(a => `<label class="chk"><input type="checkbox" data-route-agent="${esc(a.name)}" ${excluded.has(a.name) ? "" : "checked"}>
          ${esc(a.name)}</label>`).join("") || `<span class="muted">Zatiaľ žiadni.</span>`}</div>
      <div class="row gap"><button data-action="save-routing">Uložiť</button></div>
      ${noteHtml("s-routing")}
    </section>`;
  }

  function sectionRun() {
    const v = data.values;
    return `<section class="panel" id="s-run">
      <h2>Beh úloh</h2>
      <label>Súčasne bežiacich táskov ${src("max_parallel")}
        <input name="max_parallel" type="number" min="1" max="64" value="${v.max_parallel}"></label>
      <label>Pokusov na tásk ${src("max_attempts")}
        <input name="max_attempts" type="number" min="1" max="10" value="${v.max_attempts}"></label>
      <button data-action="save" data-keys="max_parallel,max_attempts">Uložiť</button>
      ${noteHtml("s-run")}
    </section>`;
  }

  function sectionServer() {
    const s = data.server;
    return `<section class="panel" id="s-server">
      <h2>Server a prístup</h2>
      <p class="muted">Tieto hodnoty sa menia v súbore <code>.env</code> na serveri a platia po reštarte služby.</p>
      <dl class="kv">
        <dt>Server</dt><dd>${esc(s.hostname)}</dd>
        <dt>Počúva na</dt><dd>${esc(s.host)}:${s.port}</dd>
        <dt>Prihlásenie</dt><dd>${s.login_user ? `zapnuté (${esc(s.login_user)}); heslo zmeníš na serveri: <code>python -m orchestrator set-password</code>` : "vypnuté – zapneš ho na serveri: <code>python -m orchestrator set-password</code>"}</dd>
        <dt>Prístupový token</dt><dd>${s.token ? "zapnutý (pre API a skripty)" : "vypnutý"}</dd>
        <dt>Konfigurácia</dt><dd><code>${esc(s.env_file)}</code>${s.env_file_exists ? "" : " (neexistuje)"}</dd>
        <dt>Databáza</dt><dd><code>${esc(s.db)}</code></dd>
        <dt>Swagger /docs</dt><dd>${s.api_docs ? "zapnutý" : "vypnutý"}</dd>
      </dl>
      ${s.token && localStorage.getItem(TOKEN_KEY) ? `<button class="ghost" data-action="forget-token">Zabudnúť token v tomto prehliadači</button>` : ""}
    </section>`;
  }

  // Adresa servera, ako ju uvidí iný počítač v LAN (nie localhost).
  function serverUrl() {
    if (!["localhost", "127.0.0.1", "::1", "[::1]"].includes(location.hostname)) return location.origin;
    const h = data.server.hostname;
    return `http://${h.includes(".") ? h : h + ".local"}:${data.server.port}`;
  }
  const installCmd = (tok) => `curl -fsSL ${serverUrl()}/node/install.sh | sh -s -- ${serverUrl()} ${tok}`;

  function nodeRow(n) {
    const l = n.live || {};
    const state = !n.paired ? ["bez agenta", ""] : l.online ? ["online", "good"] : l.connected ? ["offline", "bad"] : ["čaká na agenta", "warn"];
    const facts = [
      n.os && n.os !== "unknown" && esc(n.os),
      n.agent_version && `agent ${esc(n.agent_version)}`,
      l.claude && (l.claude.version ? `Claude Code ${esc(l.claude.version)}` : "claude nenájdené"),
      l.sessions_total != null && `${l.sessions_total} relácií${l.sessions_active ? `, ${l.sessions_active} pracuje` : ""}`,
      n.paired && n.last_seen_at && l.connected && `naposledy ${esc(fmtTime(n.last_seen_at))}`,
    ].filter(Boolean).join(" · ");
    return `<tr><td><b>${esc(n.hostname)}</b>${n.role === "server" ? ` <span class="muted small">(server)</span>` : ""}</td>
      <td><span class="pill ${state[1]}">${state[0]}</span></td>
      <td class="small">${facts || `<span class="muted">–</span>`}
        ${l.workdirs && l.workdirs.length ? `<div class="muted small">nové relácie v: ${l.workdirs.map(w => `<code>${esc(w)}</code>`).join(", ")}</div>` : ""}</td>
      <td>${n.role === "server" ? "" : n.paired
        ? `<button class="ghost" data-action="node-enroll" data-host="${esc(n.hostname)}" title="Vytvorí nový token; starý prestane platiť">Nový token</button>
           <button class="ghost" data-action="node-unpair" data-id="${esc(n.id)}">Odpojiť</button>`
        : `<button data-action="node-enroll" data-host="${esc(n.hostname)}">Pridať agenta</button>`}</td></tr>`;
  }

  function sectionNodes() {
    const e = enrolled;
    return `<section class="panel" id="s-nodes">
      <h2>Počítače v LAN (Node agent)</h2>
      <p class="muted">Node agent na inom počítači ohlási jeho relácie Claude Code a spustí na ňom <code>claude</code> priamo pri jeho súboroch
        (stránka Relácie, prepínač počítača). Agent sa sám pripája na tento server, na počítači neotvára žiadny port a dáta posiela len sem.
        Claude Code musí byť na počítači nainštalované a prihlásené (<code>claude auth login</code>).</p>
      ${nodes.length ? `<table class="agents"><thead><tr><th>Počítač</th><th>Stav</th><th>Podrobnosti</th><th></th></tr></thead>
        <tbody>${nodes.map(nodeRow).join("")}</tbody></table>` : ""}
      <div class="row gap">
        <input id="new-node" placeholder="napr. hermes.local" autocomplete="off" spellcheck="false">
        <button data-action="node-enroll">Pridať počítač</button>
      </div>
      ${e ? `<div class="note">Na počítači <b>${esc(e.hostname)}</b> spusti v Termináli pod účtom, kde je prihlásené <code>claude</code>
          (macOS aj Linux, token sa ukazuje len teraz):
          <pre class="errlog" id="node-cmd">${esc(installCmd(e.token))}</pre>
          <button data-action="node-copy">Kopírovať príkaz</button>
          <div class="muted small">Inštalátor nájde Python 3.11+, uloží konfiguráciu do <code>~/.config/orchestrator-node/env</code>
          a spustí agenta ako službu. Nové relácie sú predvolene povolené v domovskom priečinku; zúžiš ich v tom súbore (<code>ORCH_NODE_WORKDIRS</code>).
          Aktualizácia agenta: ten istý príkaz bez tokenu.</div></div>` : ""}
      ${noteHtml("s-nodes")}
    </section>`;
  }

  async function loadNodes() { nodes = await api("/api/nodes").then(json); }

  function render() {
    if (!root || !data) return;
    const y = window.scrollY;
    root.innerHTML = `<div class="settings">
      ${data.fixed ? `<div class="note warn">Server beží s pevne zadanými agentmi (test), zmeny agentov sa neprejavia.</div>` : ""}
      ${sectionCli()}${sectionClaude()}${sectionOllama()}${sectionAgents()}${sectionRouting()}${sectionNodes()}${sectionProviders()}${sectionRun()}${sectionServer()}
    </div>`;
    window.scrollTo(0, y);
  }

  // --- akcie -------------------------------------------------------------

  function fieldValue(name) {
    const el = root.querySelector(`[name="${name}"]`);
    if (el.type === "checkbox") return el.checked;
    if (el.type === "number") return Number(el.value);
    return el.value.trim();
  }

  async function save(section, patch) {
    // Posielame len zmenené hodnoty, aby ostatné ďalej platili z .env.
    patch = Object.fromEntries(Object.entries(patch).filter(([k, v]) => JSON.stringify(v) !== JSON.stringify(data.values[k])));
    if (!Object.keys(patch).length) return note(section, "Bez zmeny.");
    try {
      data = await put("/api/settings", patch);
      hosts = structuredClone(data.values.ollama_hosts);
      note(section, "Uložené a použité.");
      loadInfo().catch(() => {});
    } catch (e) { note(section, e.message, "err"); }
  }

  async function onClick(e) {
    const b = e.target.closest("[data-action]");
    if (!b || b.tagName === "INPUT") return;
    const act = b.dataset.action;
    const section = b.closest("section")?.id;
    if (act === "save") {
      const patch = Object.fromEntries(b.dataset.keys.split(",").map(k => [k, fieldValue(k)]));
      return save(section, patch);
    }
    if (act === "reset") {
      try { data = await json(await api(`/api/settings/${b.dataset.key}`, { method: "DELETE" })); hosts = structuredClone(data.values.ollama_hosts); note(section, "Vrátené na hodnotu z .env."); }
      catch (err) { note(section, err.message, "err"); }
      return;
    }
    if (act === "login" || act === "install") {
      const t = b.dataset.tool;
      b.disabled = true;
      try {
        const r = await json(await api(`/api/cli/${t}/${act}`, { method: "POST" }));
        note("cli-" + t, `Na serveri sa otvoril ${r.method} s príkazom ${r.command}. ${act === "install" ? "Po dokončení" : "Po prihlásení"} klikni Skontrolovať.`);
      } catch (err) {
        const cmd = err.detail?.command;
        note("cli-" + t, `${err.message}${cmd ? ` Spusti na serveri ručne (napr. cez SSH): ${cmd}` : ""}`, "err");
      }
      return;
    }
    if (act === "cli-refresh") {
      const t = b.dataset.tool;
      b.disabled = true;
      try {
        const st = await json(await api(`/api/cli/${t}`));
        cli = cli.map(x => x.name === t ? st : x);
        delete notes["cli-" + t];
        render();
      } catch (err) { note("cli-" + t, err.message, "err"); }
      return;
    }
    if (act === "secret-save" || act === "secret-clear") {
      const name = b.dataset.secret;
      const value = act === "secret-clear" ? "" : root.querySelector(`input[data-secret="${name}"]`).value;
      if (act === "secret-save" && !value.trim()) return note("secret-" + name, "Vlož kľúč.", "err");
      try { data = await put(`/api/secrets/${name}`, { value }); note("secret-" + name, act === "secret-clear" ? "Kľúč zmazaný." : "Kľúč uložený."); }
      catch (err) { note("secret-" + name, err.message, "err"); }
      return;
    }
    if (act === "host-add") {
      let url = root.querySelector("#new-host").value.trim().replace(/\/+$/, "");
      if (!url) return;
      if (!/^https?:\/\//.test(url)) url = "http://" + url;
      try { if (!new URL(url).port) url += ":11434"; }
      catch { return note("s-ollama", "Neplatná adresa.", "err"); }
      if (hosts.some(h => h.url === url)) return note("s-ollama", "Tento host už v zozname je.", "err");
      hosts.push({ url, models: "auto", enabled: true });
      delete notes["s-ollama"];
      render();
      return probe(hosts.length - 1);
    }
    if (act === "host-remove") { hosts.splice(Number(b.dataset.i), 1); return render(); }
    if (act === "host-undo") { hosts = structuredClone(data.values.ollama_hosts); return render(); }
    if (act === "host-probe") return probe(Number(b.dataset.i));
    if (act === "save-routing") {
      const extraModels = [...root.querySelectorAll("[data-extra-model]")].filter(x => x.checked).map(x => x.dataset.extraModel);
      const excludedAgents = [...root.querySelectorAll("[data-route-agent]")].filter(x => !x.checked).map(x => x.dataset.routeAgent);
      const keys = ["conv_model", "codex_enabled", "codex_model", "routing_delegate", "routing_summarize", "routing_max_tasks", "routing_rules"];
      return save("s-routing", { ...Object.fromEntries(keys.map(k => [k, fieldValue(k)])),
        claude_extra_models: extraModels, routing_excluded_agents: excludedAgents });
    }
    if (act === "save-ollama") return save("s-ollama", { ollama_hosts: hosts, ollama_allow_cloud: fieldValue("ollama_allow_cloud") });
    if (act === "node-enroll") {
      const input = root.querySelector("#new-node");
      const hostname = (b.dataset.host || input.value).trim();
      if (!hostname) return note("s-nodes", "Zadaj meno počítača, napr. hermes.local.", "err");
      if (b.dataset.host && !confirm(`Vytvoriť nový token pre ${hostname}? Agent so starým tokenom sa odpojí, kým ho nepreinštaluješ.`)) return;
      try {
        const r = await json(await api("/api/nodes/enroll", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ hostname }) }));
        enrolled = { hostname: r.node.hostname, token: r.token };
        delete notes["s-nodes"];
        await loadNodes();
        render();
      } catch (err) { note("s-nodes", err.message, "err"); }
      return;
    }
    if (act === "node-unpair") {
      if (!confirm("Odpojiť agenta? Jeho token prestane platiť.")) return;
      try { await json(await api(`/api/nodes/${b.dataset.id}/token`, { method: "DELETE" })); await loadNodes(); note("s-nodes", "Agent odpojený."); }
      catch (err) { note("s-nodes", err.message, "err"); }
      return;
    }
    if (act === "node-copy") {
      const text = root.querySelector("#node-cmd").textContent;
      try { await navigator.clipboard.writeText(text); note("s-nodes", "Príkaz skopírovaný."); }
      catch { note("s-nodes", "Kopírovanie nefunguje (HTTP bez https). Označ príkaz a skopíruj ho ručne.", "warn"); }
      return;
    }
    if (act === "forget-token") { localStorage.removeItem(TOKEN_KEY); location.reload(); }
  }

  async function onChange(e) {
    const el = e.target;
    const act = el.dataset.action;
    if (act === "host-enabled") { hosts[el.dataset.i].enabled = el.checked; return render(); }
    if (act === "host-mode") {
      const h = hosts[el.dataset.i];
      if (el.value === "auto") h.models = "auto";
      else {
        const p = probes[h.url];
        h.models = p && p.ok ? p.models.filter(m => !m.embedding && (!m.cloud || data.values.ollama_allow_cloud)).map(m => m.name) : [];
      }
      return render();
    }
    if (act === "host-model") {
      const h = hosts[el.dataset.i];
      const set = new Set(h.models === "auto" ? [] : h.models);
      el.checked ? set.add(el.dataset.model) : set.delete(el.dataset.model);
      h.models = [...set];
      return render();
    }
    if (act === "agent-toggle") {
      const set = new Set(data.values.disabled_agents);
      el.checked ? set.delete(el.dataset.name) : set.add(el.dataset.name);
      return save("s-agents", { disabled_agents: [...set] });
    }
  }

  async function probe(i) {
    const h = hosts[i];
    probes[h.url] = { ok: false, error: "testujem…", models: [] };
    render();
    try { probes[h.url] = await json(await api(`/api/ollama/probe?url=${encodeURIComponent(h.url)}`)); }
    catch (err) { probes[h.url] = { ok: false, error: err.message, models: [] }; }
    render();
  }

  return {
    async show(el) {
      if (root !== el) {
        root = el;
        root.addEventListener("click", onClick);
        root.addEventListener("change", onChange);
      }
      if (!data) root.innerHTML = `<p class="muted">Načítavam nastavenia…</p>`;
      try { await load(); render(); }
      catch (err) { root.innerHTML = `<div class="note err">Nastavenia sa nepodarilo načítať: ${esc(err.message)}</div>`; }
    },
  };
})();
