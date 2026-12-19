// Stránka Štatistiky + pomocné funkcie pre spotrebu pri úlohách.
// Používa api() a esc() z index.html.

// Farby providerov sú pevne priradené entite (nie poradiu), viď stats.css.
const PROVIDERS = {
  "claude-cli": { label: "Claude (predplatné)", slot: 1 },
  "ollama": { label: "Ollama (lokálne)", slot: 2 },
  "claude-api": { label: "Claude API", slot: 3 },
  "mock": { label: "Testovací", slot: 4 },
};
const provSlot = p => PROVIDERS[p]?.slot || 0;

function fmtTok(n) {
  n = Number(n) || 0;
  if (n >= 1e6) return (n / 1e6).toLocaleString("sk", { maximumFractionDigits: 1 }) + " M";
  if (n >= 1e3) return (n / 1e3).toLocaleString("sk", { maximumFractionDigits: 1 }) + " K";
  return n.toLocaleString("sk");
}
const fmtUsd = n => (Number(n) || 0) > 0 ? "$" + Number(n).toLocaleString("sk", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "–";
const usageTokens = u => u ? ["input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"].reduce((a, k) => a + (Number(u[k]) || 0), 0) : 0;

// Súčet spotreby úlohy (plánovač + všetky pokusy) pre riadok pod názvom úlohy.
function taskUsageLine(t) {
  let tok = usageTokens(t.planner_usage), cost = Number(t.planner_usage?.cost_usd) || 0, calls = t.planner_usage ? 1 : 0;
  for (const s of t.stages) for (const st of s.subtasks) for (const r of st.runs) {
    tok += usageTokens(r.usage); cost += Number(r.usage?.cost_usd) || 0; calls += 1;
  }
  if (!calls) return "";
  return ` · ${fmtTok(tok)} tokenov${cost > 0 ? ` · ${fmtUsd(cost)} API ekv.` : ""}`;
}

// Pás kontextu jedného volania (ako v Claude desktop): vstup, cache, výstup, voľné.
const CTX_PARTS = [
  ["input_tokens", "vstup", 1], ["cache_read_tokens", "čítanie z cache", 2],
  ["cache_write_tokens", "zápis do cache", 3], ["output_tokens", "výstup", 4],
];
function contextBar(u) {
  if (!u) return "";
  const used = usageTokens(u);
  if (!used) return "";
  const win = Number(u.context_window) || 0;
  const total = Math.max(win, used);
  // Bez známej veľkosti kontextu (napr. Ollama) pás nekreslíme – vyzeral by plný.
  const segs = !win ? "" : CTX_PARTS.filter(([k]) => u[k]).map(([k, label, slot]) =>
    `<span class="seg s${slot}" style="width:${(100 * u[k] / total).toFixed(2)}%" title="${label}: ${fmtTok(u[k])}"></span>`).join("");
  const pct = win ? `${Math.round(100 * used / win)} % kontextu · ` : "";
  const parts = CTX_PARTS.filter(([k]) => u[k]).map(([k, label]) => `${label} ${fmtTok(u[k])}`).join(", ");
  const keyed = CTX_PARTS.filter(([k]) => u[k]).map(([k, label, slot]) =>
    `<span class="key"><span class="dot s${slot}"></span>${label} ${fmtTok(u[k])}</span>`).join(" ");
  const extra = [u.duration_ms ? `${(u.duration_ms / 1000).toLocaleString("sk", { maximumFractionDigits: 1 })} s` : "",
    u.cost_usd > 0 ? `${fmtUsd(u.cost_usd)} API ekv.` : ""].filter(Boolean).join(" · ");
  return `<div class="ctx">${segs ? `<div class="ctxbar" role="img" aria-label="${esc(pct + parts)}">${segs}</div>` : ""}
    <div class="ctxtext">${pct}${fmtTok(used)}${win ? ` / ${fmtTok(win)}` : ""} tokenov · ${segs ? keyed : esc(parts)}${extra ? ` · ${extra}` : ""}</div></div>`;
}

const Stats = (() => {
  let root = null, days = 7, data = null, cli = null;
  const tip = () => document.getElementById("viz-tip");

  async function load() {
    const tz = -new Date().getTimezoneOffset();
    const [r, c] = await Promise.all([api(`/api/stats?days=${days}&tz_offset=${tz}`), api("/api/cli/claude").catch(() => null)]);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    data = await r.json();
    cli = c && c.ok ? await c.json() : null;
  }

  function tiles() {
    const t = data.totals;
    const tile = (label, value, sub = "") => `<div class="tile"><div class="tl">${label}</div><div class="tv">${value}</div>${sub ? `<div class="ts">${sub}</div>` : ""}</div>`;
    return `<div class="tiles">
      ${tile("Tokeny spolu", fmtTok(t.tokens), `vstup ${fmtTok(t.input_tokens)} · výstup ${fmtTok(t.output_tokens)} · cache ${fmtTok(t.cache_read_tokens + t.cache_write_tokens)}`)}
      ${tile("API ekvivalent", fmtUsd(t.cost_usd), "koľko by to stálo cez API; predplatné sa neplatí za tokeny")}
      ${tile("Úlohy / volania", `${t.tasks} / ${t.calls}`, t.failed ? `${t.failed} neúspešných pokusov` : "bez chýb")}
      ${tile("Čas modelov", fmtDur(t.duration_ms))}
    </div>`;
  }
  const fmtDur = ms => { const s = Math.round((ms || 0) / 1000); return s < 60 ? `${s} s` : s < 3600 ? `${Math.floor(s / 60)} min` : `${(s / 3600).toLocaleString("sk", { maximumFractionDigits: 1 })} h`; };

  function limits() {
    const rl = data.limits.claude || {};
    const kinds = { five_hour: "5-hodinový limit", seven_day: "Týždenný limit", seven_day_opus: "Týždenný limit (Opus)" };
    const st = { allowed: ["v poriadku", "good"], allowed_warning: ["blíži sa k limitu", "warn"], rejected: ["vyčerpaný", "bad"] };
    const rows = Object.entries(rl).map(([k, v]) => {
      const [label, cls] = st[v.status] || [v.status || "neznámy", ""];
      const util = typeof v.utilization === "number" ? ` · využité ${Math.round(v.utilization * (v.utilization <= 1 ? 100 : 1))} %` : "";
      const reset = v.resetsAt ? ` · obnoví sa ${new Date(v.resetsAt * (v.resetsAt < 1e12 ? 1000 : 1)).toLocaleString("sk")}` : "";
      return `<li><b>${esc(kinds[k] || k)}</b> <span class="pill ${cls}">${esc(label)}</span>${util}${reset}</li>`;
    }).join("");
    const sub = cli?.auth?.subscriptionType ? `predplatné <b>${esc(cli.auth.subscriptionType)}</b>` : cli?.logged_in === false ? "claude CLI nie je prihlásené" : "";
    const recent = data.limits.rate_limited_recent.map(r =>
      `<li>${esc(fmtTime(r.at))} · ${esc(r.agent)}: <span class="muted">${esc(r.message)}</span></li>`).join("");
    return `<section class="panel"><h2>Limity predplatného Claude</h2>
      ${sub ? `<p>${sub}</p>` : ""}
      ${rows ? `<ul class="plain">${rows}</ul>` : `<p class="muted">Stav limitov zatiaľ nie je známy. Claude CLI ho hlási pri volaniach, takže sa zobrazí po prvej úlohe cez predplatné (od reštartu servera). Presné percentá vidno v Claude appke alebo príkazom <code>/usage</code> v claude.</p>`}
      ${recent ? `<h3>Naposledy narazené na limit</h3><ul class="plain small">${recent}</ul>` : ""}
    </section>`;
  }

  function shareList(rows, keyFn, labelFn) {
    if (!rows.length) return `<p class="muted">Za toto obdobie žiadna spotreba.</p>`;
    return `<table class="share"><thead><tr><th>Provider / model</th><th class="num">Tokeny</th><th class="num">Podiel</th><th class="num">Volania</th><th class="num">API ekv.</th><th class="bar-col"></th></tr></thead><tbody>
      ${rows.map(r => `<tr>
        <td><span class="dot s${provSlot(r.provider)}"></span>${labelFn(r)}</td>
        <td class="num">${fmtTok(r.tokens)}</td><td class="num">${r.share.toLocaleString("sk")} %</td>
        <td class="num">${r.calls}${r.failed ? ` <span class="muted">(${r.failed}×✗)</span>` : ""}</td>
        <td class="num">${fmtUsd(r.cost_usd)}</td>
        <td class="bar-col"><span class="hbar s${provSlot(r.provider)}" style="width:${Math.max(r.share, r.tokens ? 1 : 0)}%"></span></td></tr>`).join("")}
    </tbody></table>`;
  }

  function daily() {
    const rows = data.by_day;
    if (!rows.length) return "";
    const max = Math.max(...rows.map(r => r.tokens), 1);
    const provs = Object.keys(PROVIDERS).filter(p => rows.some(r => r.by_provider[p]));
    const legend = provs.length > 1 ? `<div class="legend">${provs.map(p => `<span><span class="dot s${provSlot(p)}"></span>${PROVIDERS[p].label}</span>`).join("")}</div>` : "";
    const cols = rows.map(r => {
      const segs = provs.filter(p => r.by_provider[p]).map(p =>
        `<span class="cseg s${provSlot(p)}" style="height:${(100 * r.by_provider[p] / max).toFixed(2)}%"></span>`).join("");
      const tipText = `${new Date(r.day + "T12:00").toLocaleDateString("sk", { weekday: "short", day: "numeric", month: "numeric" })}|${fmtTok(r.tokens)} tokenov · ${r.calls} volaní${r.cost_usd ? ` · ${fmtUsd(r.cost_usd)}` : ""}|${provs.filter(p => r.by_provider[p]).map(p => `${PROVIDERS[p].label}: ${fmtTok(r.by_provider[p])}`).join("|")}`;
      return `<div class="col" data-tip="${esc(tipText)}"><div class="stack">${segs}</div><div class="cl">${esc(r.day.slice(8))}.${esc(r.day.slice(5, 7))}.</div></div>`;
    }).join("");
    return `<section class="panel"><h2>Spotreba po dňoch</h2>${legend}
      <div class="cols" aria-label="Tokeny po dňoch">${cols}</div>
      <div class="muted small">Maximum: ${fmtTok(max)} tokenov za deň</div></section>`;
  }

  function tasksTable() {
    if (!data.tasks.length) return "";
    return `<section class="panel"><h2>Najnáročnejšie úlohy</h2><table class="share"><thead><tr>
      <th>Úloha</th><th>Zadaná</th><th class="num">Tokeny</th><th class="num">Volania</th><th class="num">API ekv.</th></tr></thead><tbody>
      ${data.tasks.map(t => `<tr><td>${esc(t.title)} <span class="badge ${esc(t.status)}">${LABEL[t.status] || esc(t.status)}</span></td>
        <td class="muted">${esc(fmtTime(t.created_at))}</td><td class="num">${fmtTok(t.tokens)}</td>
        <td class="num">${t.calls}</td><td class="num">${fmtUsd(t.cost_usd)}</td></tr>`).join("")}
    </tbody></table></section>`;
  }

  function render() {
    const opts = [[1, "Dnes"], [7, "7 dní"], [30, "30 dní"], [0, "Všetko"]];
    root.innerHTML = `<div class="stats">
      <div class="filters" role="group" aria-label="Obdobie">${opts.map(([d, l]) =>
        `<button class="${d === days ? "on" : ""}" data-days="${d}">${l}</button>`).join("")}</div>
      ${tiles()}
      ${limits()}
      <section class="panel"><h2>Podľa providera</h2>${shareList(data.by_provider, r => r.provider, r => esc(r.label))}</section>
      <section class="panel"><h2>Podľa modelu</h2>${shareList(data.by_model, r => r.model, r => `${esc(r.model)} <span class="muted small">${esc(r.label)}</span>`)}</section>
      ${daily()}
      ${tasksTable()}
      <p class="muted small">Tokeny hlásia samotní provideri (claude CLI, Ollama). „API ekvivalent“ je cena, ktorú by volania stáli cez Claude API; pri predplatnom sa za tokeny neplatí, ale míňajú limity.</p>
    </div>`;
  }

  function onMove(e) {
    const col = e.target.closest("[data-tip]");
    const t = tip();
    if (!col) { t.hidden = true; return; }
    const [head, ...lines] = col.dataset.tip.split("|");
    t.innerHTML = `<b>${esc(head)}</b>${lines.map(l => `<div>${esc(l)}</div>`).join("")}`;
    t.hidden = false;
    t.style.left = `${Math.min(e.clientX + 14, innerWidth - t.offsetWidth - 8)}px`;
    t.style.top = `${e.clientY + 14}px`;
  }

  return {
    async show(el) {
      if (root !== el) {
        root = el;
        root.addEventListener("click", async e => {
          const b = e.target.closest("[data-days]");
          if (!b) return;
          days = Number(b.dataset.days);
          await this.show(root);
        });
        root.addEventListener("mousemove", onMove);
        root.addEventListener("mouseleave", () => { tip().hidden = true; });
      }
      if (!data) root.innerHTML = `<p class="muted">Načítavam štatistiky…</p>`;
      try { await load(); render(); }
      catch (err) { root.innerHTML = `<div class="note err">Štatistiky sa nepodarilo načítať: ${esc(err.message)}</div>`; }
    },
  };
})();
