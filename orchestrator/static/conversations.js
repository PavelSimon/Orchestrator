// Stránka Konverzácie: dlhodobé rozhovory s orchestrátorom (Claude), ktorý si pamätá priebeh
// a časť práce deleguje lacnejším modelom. Rozhodnutie o smerovaní a jeho dôvod sú vidno pri
// každej správe; delegované tásky sú aj v Úlohách a Štatistikách.
// Používa api(), esc(), fmtTime() a badge() z index.html.
const Conversations = (() => {
  let root = null;
  let timer = null;
  let list = [];                 // zoznam konverzácií
  let current = null;            // id otvorenej konverzácie
  let conv = null;               // detail otvorenej konverzácie (bez správ)
  let msgs = [];                 // správy otvorenej konverzácie
  let showArchived = false;
  let agents = [];               // GET /api/agents (kto môže dostať tásky)
  const drafts = new Map();      // id -> rozpísaná správa
  let error = "";
  let stickBottom = true;
  let nodes = {};                // id uzla -> hostname
  const sessHist = new Map();    // id konverzácie -> {messages} | {error} (história relácie pred konverzáciou)

  async function json(r) {
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail : `HTTP ${r.status}`);
    return body;
  }
  const send = (path, method, body) => api(path, { method, headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body) }).then(json);

  const ROLE = { user: "Ty", assistant: "Orchestrátor", route: "Smerovanie", delegation: "Delegované tásky",
    system: "Systém", error: "Chyba" };
  const ST = { succeeded: ["hotovo", "good"], failed: ["zlyhalo", "bad"], cancelled: ["zrušené", ""] };
  const text = t => `<div class="msg-text">${esc(t)}</div>`;
  const taskLink = id => id ? ` · <a href="#/ulohy/${encodeURIComponent(id)}">v Úlohách</a>` : "";

  function tokens(u) {
    if (!u) return "";
    const n = (u.input_tokens || 0) + (u.output_tokens || 0) + (u.cache_read_tokens || 0) + (u.cache_write_tokens || 0);
    return n ? ` · ${n.toLocaleString("sk")} tokenov` : "";
  }

  function msgHtml(m) {
    const meta = m.meta || {};
    const when = `<span class="muted small">${esc(fmtTime(m.created_at))}</span>`;
    if (m.role === "route") {
      const deleg = meta.route === "delegate";
      const who = meta.model ? `${esc(meta.model)}` : esc(meta.router || "");
      const head = deleg
        ? `deleguje ${meta.tasks.length} tásk${meta.tasks.length === 1 ? "" : meta.tasks.length < 5 ? "y" : "ov"}`
        : "odpovedá sám";
      const tasks = deleg ? `<ul class="route-tasks">${meta.tasks.map(t =>
        `<li><b>${esc(t.agent)}</b> – ${esc(t.title)}${t.why ? ` <span class="muted">(${esc(t.why)})</span>` : ""}</li>`).join("")}</ul>` : "";
      const tools = (meta.tools || []).length
        ? `<details class="small"><summary class="muted">Relácia sama použila ${meta.tools.length} nástroj(ov)</summary><div class="msg-tools muted">${meta.tools.map(esc).join("<br>")}</div></details>` : "";
      const denied = (meta.denials || []).length
        ? `<div class="note warn small">Odmietnuté nástroje (nie sú povolené v nastaveniach Claude Code): ${meta.denials.map(esc).join(", ")}</div>` : "";
      const unknown = (meta.unknown_agents || []).length
        ? `<div class="muted small">Neznámych vykonávateľov orchestrátor vynechal: ${meta.unknown_agents.map(esc).join(", ")}</div>` : "";
      return `<div class="cmsg route ${deleg ? "deleg" : ""}"><div class="route-head"><span class="route-ico" aria-hidden="true">⇄</span>
          <b>Orchestrátor ${head}</b> <span class="muted small">${who}${tokens(meta.usage)}${taskLink(meta.task_id)}</span> ${when}</div>
        <div class="route-why">${esc(m.content)}</div>${tasks}${tools}${denied}${unknown}</div>`;
    }
    if (m.role === "delegation") {
      const rs = meta.results || [];
      return `<details class="cmsg delegation"><summary><b>Výsledky delegovaných táskov</b>
          ${rs.map(r => { const [l, c] = ST[r.status] || [r.status, ""]; return `<span class="pill ${c}">${esc(r.agent)}: ${l}</span>`; }).join(" ")}
          ${when}</summary>
        ${rs.map(r => `<div class="deleg-item"><div><b>${esc(r.title)}</b> <span class="muted small">→ ${esc(r.agent)}${r.attempts > 1 ? ` · ${r.attempts} pokusy` : ""}</span></div>
          ${r.error ? `<div class="err small">${esc(r.error)}</div>` : ""}${r.result ? `<pre>${esc(r.result)}</pre>` : ""}</div>`).join("")}
      </details>`;
    }
    const extra = m.role === "assistant" && (meta.tools || []).length
      ? `<details class="small"><summary class="muted">${meta.tools.length} nástroj(ov) pri zapracovaní</summary><div class="msg-tools muted">${meta.tools.map(esc).join("<br>")}</div></details>` : "";
    const by = m.role === "assistant" && meta.by ? ` <span class="muted small">(${esc(meta.by)}${meta.summarized === false ? ", bez zhrnutia" : ""})</span>` : "";
    return `<div class="cmsg ${esc(m.role)}"><div class="msg-who">${ROLE[m.role] || esc(m.role)}${by} ${when}</div>${text(m.content)}${extra}</div>`;
  }

  // História relácie Claude Code spred vzniku konverzácie (čítaná zo súborov relácie).
  function sessionHistory() {
    const h = sessHist.get(current);
    if (!conv.cc.session_id) return `<p class="muted small">Nová relácia – vznikne prvou správou.</p>`;
    if (!h) return `<p class="muted small">Načítavam históriu relácie…</p>`;
    if (h.error) return `<p class="muted small">História relácie sa nedá načítať: ${esc(h.error)}</p>`;
    const since = new Date(conv.created_at);
    const before = h.messages.filter(m => !m.at || new Date(m.at) < since);
    if (!before.length) return "";
    return `<details class="cmsg sess-before" ${msgs.length ? "" : "open"}><summary class="muted small">História relácie pred touto konverzáciou
        (${h.total > h.messages.length ? `posledných ${before.length} z ${h.total}` : before.length} správ)</summary>
      ${before.map(m => `<div class="msg ${m.role}"><div class="msg-who">${m.role === "user" ? "Ty" : "Claude"} <span class="muted small">${esc(fmtTime(m.at))}</span></div>
        ${m.text ? text(m.text) : ""}${(m.tools || []).length ? `<div class="msg-tools muted small">${m.tools.map(esc).join("<br>")}</div>` : ""}</div>`).join("")}
    </details>`;
  }

  function liveBlock() {
    const j = conv.live;
    const items = j && (j.items || []).slice(-12).map(i => i.type === "tool"
      ? `<div class="msg-tools muted small">${esc(i.text)}</div>` : `<div class="msg-text small">${esc(i.text.slice(0, 1200))}</div>`).join("");
    return `<div class="cmsg thinking"><span class="badge running">${conv.cc ? "relácia pracuje" : "orchestrátor pracuje"}</span>${items ? `<div class="live-items">${items}</div>` : ""}</div>`;
  }

  async function loadSessionHistory() {
    const cc = conv && conv.cc;
    if (!cc || !cc.session_id || sessHist.has(current)) return;
    const base = cc.node === "server" ? "/api" : `/api/nodes/${encodeURIComponent(cc.node)}`;
    const id = current;
    try {
      sessHist.set(id, await api(`${base}/claude-sessions/${encodeURIComponent(cc.session_id)}/history?limit=60`).then(json));
    } catch (e) { sessHist.set(id, { error: e.message }); }
    if (id === current) render();
  }

  function listHtml() {
    // Výpis v tvare „server / pôvodný názov / prompt“; čas a počet správ sú v tooltipe.
    const items = list.map(c => {
      const host = c.cc ? (c.cc.node === "server" ? "server" : nodes[c.cc.node] || "počítač") : "server";
      const prompt = c.prompt || c.preview || "bez správ";
      const tip = `${host} / ${c.title} / ${prompt}\n${fmtTime(c.last_message_at || c.created_at)} · ${c.messages} správ`;
      return `<a class="conv-item ${c.id === current ? "active" : ""}" href="#/konverzacie/${encodeURIComponent(c.id)}" title="${esc(tip)}">
        <div class="conv-line">${c.cc ? `<span class="conv-kind" title="Relácia Claude Code">⌘</span> ` : ""}<span class="conv-host">${esc(host)}</span><span class="conv-sep"> / </span><b>${esc(c.title)}</b><span class="conv-sep"> / </span><span class="muted">${esc(prompt)}</span>${c.status === "busy" ? ` <span class="badge running">pracuje</span>` : ""}</div></a>`;
    }).join("");
    return `<aside class="conv-list">
      <button class="primary" type="button" data-act="new">+ Nová konverzácia</button>
      ${items || `<p class="muted small">${showArchived ? "Žiadne archivované." : "Zatiaľ žiadna konverzácia."}</p>`}
      <button class="link" type="button" data-act="archived">${showArchived ? "← aktívne konverzácie" : "archivované"}</button>
    </aside>`;
  }

  function executorsLine() {
    const names = agents.map(a => a.name);
    return names.length ? `Môže delegovať na: ${names.map(esc).join(", ")} · <a href="#/nastavenia">pravidlá smerovania</a>` : "";
  }

  function chatHtml() {
    if (!current) {
      return `<section class="conv-chat empty"><div>
        <h3>Trvalé konverzácie</h3>
        <p class="muted">Rozhovor, ktorý si pamätá celý priebeh a pokračuje ďalej, aj po reštarte servera.
        Claude v ňom robí orchestrátora: pri každej správe rozhodne, či odpovie sám, alebo prácu zadá
        lacnejšiemu modelu (lokálny model v LAN, slabší Claude, Codex). Prečo sa tak rozhodol, uvidíš pri správe.</p>
        <p class="muted small">${executorsLine()}</p>
        <form class="conv-form" data-new="1"><textarea name="text" rows="3" placeholder="Začni novú konverzáciu…"></textarea>
          <div class="row gap"><button class="primary" type="submit">Začať</button></div></form></div></section>`;
    }
    if (!conv) return `<section class="conv-chat"><p class="muted">Načítavam…</p></section>`;
    const busy = conv.status === "busy";
    const cc = conv.cc;
    const host = cc ? (cc.node === "server" ? "server" : nodes[cc.node] || "počítač") : "";
    const resume = cc ? (cc.session_id
      ? `<details class="small conv-term"><summary class="muted">Pokračovať v termináli</summary>
          <pre class="errlog">cd ${esc(JSON.stringify(cc.cwd || "?"))} &amp;&amp; claude --resume ${esc(cc.session_id)}</pre>
          <div class="muted">Kým je relácia otvorená v termináli alebo v appke, správy odtiaľto sa neodošlú (dva procesy by zapisovali naraz).</div></details>` : "")
      : conv.session_id
      ? `<details class="small conv-term"><summary class="muted">Pokračovať v termináli na serveri</summary>
          <pre class="errlog">cd ${esc(JSON.stringify(conv.workdir))} &amp;&amp; claude --resume ${esc(conv.session_id)}</pre>
          <div class="muted">Je to tá istá relácia orchestrátora. Kým v nej pracuješ v termináli, neposielaj sem správy.</div></details>` : "";
    return `<section class="conv-chat">
      <header class="conv-head">
        <div class="conv-head-main"><h3>${esc(conv.title)}</h3>
          <div class="muted small">${cc
            ? `Relácia Claude Code na <b>${esc(host)}</b> · <code>${esc(cc.cwd || "?")}</code>${cc.session_id ? ` · <a href="#/relacie/${encodeURIComponent(cc.node)}/${encodeURIComponent(cc.session_id)}">v Reláciách</a>` : ""}`
            : `Orchestrátor: ${esc(conv.model || "model z Nastavení")}`}${conv.archived ? " · archivovaná" : ""}</div>
          ${cc ? `<label class="chk small"><input type="checkbox" data-act="mode" ${cc.permission_mode === "acceptEdits" ? "checked" : ""}> úpravy súborov bez pýtania</label>` : ""}</div>
        <div class="row gap">
          <button class="ghost" type="button" data-act="rename">Premenovať</button>
          ${cc ? "" : `<button class="ghost" type="button" data-act="model">Model</button>`}
          <button class="ghost" type="button" data-act="archive">${conv.archived ? "Obnoviť" : "Archivovať"}</button>
          <button class="ghost danger" type="button" data-act="delete" ${busy ? "disabled" : ""}>Zmazať</button>
        </div>
      </header>
      ${resume}
      <div class="conv-msgs" id="conv-msgs">${cc ? sessionHistory() : ""}${msgs.map(msgHtml).join("") || (cc ? "" : `<p class="muted">Napíš prvú správu.</p>`)}
        ${busy ? liveBlock() : ""}</div>
      ${error ? `<div class="note err">${esc(error)}</div>` : ""}
      <form class="conv-form">
        <textarea name="text" rows="3" placeholder="${busy ? "Počkaj, kým orchestrátor dokončí odpoveď…" : "Správa (Enter odošle, Shift+Enter nový riadok)"}">${esc(drafts.get(current) || "")}</textarea>
        <div class="row gap">${busy ? `<button type="button" data-act="stop">Zastaviť</button>` : `<button class="primary" type="submit">Odoslať</button>`}
          <span class="muted small">${executorsLine()}</span></div>
      </form>
    </section>`;
  }

  function render() {
    if (!root) return;
    const box = document.getElementById("conv-msgs");
    if (box) stickBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    const ta = root.querySelector(".conv-form textarea");
    const focused = ta && document.activeElement === ta;
    const sel = focused ? [ta.selectionStart, ta.selectionEnd] : null;
    root.innerHTML = `<div class="conv">${listHtml()}${chatHtml()}</div>`;
    const nb = document.getElementById("conv-msgs");
    if (nb && stickBottom) nb.scrollTop = nb.scrollHeight;
    if (focused) {
      const t = root.querySelector(".conv-form textarea");
      if (t) { t.focus(); t.setSelectionRange(...sel); }
    }
  }

  async function loadList() {
    list = await api(`/api/conversations${showArchived ? "?archived=true" : ""}`).then(json);
  }

  async function loadCurrent(full = false) {
    if (!current) { conv = null; msgs = []; return; }
    const after = full ? 0 : (msgs[msgs.length - 1]?.seq || 0);
    try {
      const d = await api(`/api/conversations/${encodeURIComponent(current)}?after=${after}`).then(json);
      const { messages_out, ...rest } = d;
      conv = rest;
      msgs = full ? messages_out : msgs.concat(messages_out);
    } catch (e) { conv = null; msgs = []; error = e.message; current = null; }
  }

  async function tick(full = false) {
    try {
      await Promise.all([loadList(), loadCurrent(full)]);
      // Prepisuj len keď sa niečo zmenilo, aby sa nerušilo písanie.
      const sig = JSON.stringify([list.map(c => [c.id, c.status, c.messages, c.title]), conv && [conv.status, conv.title, conv.model, conv.archived, conv.cc, (conv.live?.items || []).length], msgs.length]);
      if (full || sig !== tick.sig) { tick.sig = sig; render(); }
      loadSessionHistory();
    } catch (e) { /* server dočasne nedostupný */ }
  }

  async function submit(form) {
    const ta = form.querySelector("textarea");
    const t = ta.value.trim();
    if (!t) return;
    error = "";
    try {
      if (form.dataset.new || !current) {
        const c = await send("/api/conversations", "POST", { message: t });
        location.hash = `#/konverzacie/${encodeURIComponent(c.id)}`;
        return;
      }
      await send(`/api/conversations/${encodeURIComponent(current)}/messages`, "POST", { text: t });
      drafts.delete(current);
      stickBottom = true;
      await tick();
    } catch (e) { error = e.message; render(); }
  }

  async function onClick(e) {
    const b = e.target.closest("[data-act]");
    if (!b) return;
    const act = b.dataset.act;
    const path = current && `/api/conversations/${encodeURIComponent(current)}`;
    try {
      if (act === "new") { location.hash = "#/konverzacie"; current = null; conv = null; msgs = []; render(); root.querySelector("textarea")?.focus(); }
      else if (act === "archived") { showArchived = !showArchived; await tick(); }
      else if (act === "stop") { await send(`${path}/stop`, "POST"); await tick(); }
      else if (act === "rename") {
        const t = prompt("Nový názov konverzácie:", conv.title);
        if (t && t.trim()) { await send(path, "PATCH", { title: t.trim() }); await tick(); }
      } else if (act === "model") {
        const t = prompt("Model orchestrátora pre túto konverzáciu (prázdne = podľa Nastavení), napr. claude-opus-5-5 alebo claude-sonnet-5-5:", conv.model || "");
        if (t !== null) { await send(path, "PATCH", { model: t.trim() }); await tick(); }
      } else if (act === "archive") { await send(path, "PATCH", { archived: !conv.archived }); await tick(); }
      else if (act === "delete") {
        if (!confirm(`Zmazať konverzáciu „${conv.title}“? Úlohy v Úlohách ostanú.`)) return;
        await api(path, { method: "DELETE" });
        location.hash = "#/konverzacie";
      }
    } catch (err) { error = err.message; render(); }
  }

  function bind(el) {
    el.addEventListener("click", onClick);
    el.addEventListener("submit", e => { e.preventDefault(); submit(e.target); });
    el.addEventListener("input", e => { if (e.target.matches(".conv-form textarea") && current) drafts.set(current, e.target.value); });
    el.addEventListener("keydown", e => {
      if (e.target.matches(".conv-form textarea") && e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        if (conv?.status !== "busy") submit(e.target.form);
      }
    });
  }

  return {
    async show(el, id) {
      if (root !== el) { root = el; bind(el); }
      const changed = (id || null) !== current;
      current = id || null;
      if (changed) { conv = null; msgs = []; error = ""; stickBottom = true; }
      agents = await api("/api/agents").then(json).catch(() => []);
      nodes = Object.fromEntries((await api("/api/nodes").then(json).catch(() => [])).map(n => [n.id, n.hostname]));
      await tick(true);
      clearInterval(timer);
      timer = setInterval(() => { if (!document.hidden) tick(); }, 1500);
    },
    stop() { clearInterval(timer); timer = null; },
  };
})();
