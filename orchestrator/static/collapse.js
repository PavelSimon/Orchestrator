// Zbaľovateľné sekcie naprieč stránkami. Stav sa pamätá v tomto prehliadači (localStorage).
//
// Každá `section.panel` s nadpisom <h2> sa dá zbaliť kliknutím na nadpis (alebo Enter/medzerník).
// Kľúč sekcie: atribút data-collapse, inak id sekcie, inak prvý text nadpisu, vždy s menom stránky.
// Stránky svoj obsah prekresľujú cez innerHTML, preto stav aplikuje MutationObserver na nové sekcie.
const Collapse = (() => {
  const STORE = "orch-collapsed";
  const MAX_KEYS = 400;
  let keys;
  try { keys = new Set(JSON.parse(localStorage.getItem(STORE) || "[]")); } catch { keys = new Set(); }
  const save = () => {
    // Najstaršie kľúče (napr. dávno zmazané úlohy) vypadnú, aby úložisko nerástlo donekonečna.
    const arr = [...keys].slice(-MAX_KEYS);
    keys = new Set(arr);
    localStorage.setItem(STORE, JSON.stringify(arr));
  };

  const has = k => keys.has(k);
  function set(k, collapsed) {
    keys.delete(k);              // presun na koniec = naposledy použité
    if (collapsed) keys.add(k);
    save();
  }
  const toggle = k => { set(k, !has(k)); return has(k); };

  function viewOf(el) { return el.closest(".view")?.id?.replace(/^view-/, "") || "page"; }
  function keyOf(panel) {
    if (panel.dataset.collapse) return panel.dataset.collapse;
    const h = panel.querySelector(":scope > h2");
    const text = panel.id || [...(h?.childNodes || [])].find(n => n.nodeType === 3 && n.textContent.trim())?.textContent.trim() || "";
    return text ? `${viewOf(panel)}:${text}` : null;
  }

  function apply(panel) {
    const h = panel.querySelector(":scope > h2");
    const k = keyOf(panel);
    if (!h || !k) return;
    panel.classList.add("collapsible");
    panel.classList.toggle("collapsed", has(k));
    h.setAttribute("role", "button");
    h.tabIndex = 0;
    h.setAttribute("aria-expanded", String(!has(k)));
    h.title = has(k) ? "Rozbaliť sekciu" : "Zbaliť sekciu";
  }
  function scan(root) {
    if (root.nodeType !== 1) return;
    if (root.matches("section.panel")) apply(root);
    root.querySelectorAll("section.panel").forEach(apply);
  }

  // Interaktívne prvky v nadpise (tlačidlá, odkazy) sekciu nezbaľujú.
  const INTERACTIVE = "button, a, input, select, textarea, label";
  function onActivate(e) {
    const h = e.target.closest("section.panel.collapsible > h2");
    if (!h || e.target.closest(INTERACTIVE)) return;
    if (e.type === "keydown" && e.key !== "Enter" && e.key !== " ") return;
    e.preventDefault();
    const panel = h.parentElement;
    const k = keyOf(panel);
    if (!k) return;
    toggle(k);
    apply(panel);
  }

  // Zbaliť/rozbaliť všetky sekcie (aj karty úloh) na viditeľnej stránke.
  function all(collapsed) {
    const view = document.querySelector(".view:not([hidden])");
    if (!view) return;
    view.querySelectorAll("section.panel.collapsible").forEach(p => { const k = keyOf(p); if (k) { set(k, collapsed); apply(p); } });
    view.querySelectorAll("[data-collapse-item]").forEach(el => set(el.dataset.collapseItem, collapsed));
    view.dispatchEvent(new CustomEvent("collapse-all", { detail: { collapsed } }));
  }

  function init() {
    scan(document.body);
    new MutationObserver(muts => { for (const m of muts) m.addedNodes.forEach(scan); })
      .observe(document.body, { childList: true, subtree: true });
    document.addEventListener("click", onActivate);
    document.addEventListener("keydown", onActivate);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();

  return { has, set, toggle, all };
})();
