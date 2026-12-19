// Svetlý / tmavý / systémový režim. Voľba sa pamätá v tomto prehliadači (localStorage).
// Skript beží v <head>, aby sa stránka nevykreslila najprv v nesprávnych farbách.
(function () {
  const KEY = "orch-theme";
  const MODES = ["system", "light", "dark"];
  const LABEL = { system: "◐ Systém", light: "☀ Svetlý", dark: "☾ Tmavý" };
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const pref = () => { const m = localStorage.getItem(KEY); return MODES.includes(m) ? m : "system"; };
  function apply() {
    const m = pref();
    const dark = m === "dark" || (m === "system" && media.matches);
    document.documentElement.dataset.theme = dark ? "dark" : "light";
    document.documentElement.style.colorScheme = dark ? "dark" : "light";
    document.querySelectorAll("[data-theme-toggle]").forEach(b => {
      b.textContent = LABEL[m];
      b.title = `Režim zobrazenia: ${LABEL[m].slice(2).toLowerCase()} (klikni pre zmenu)`;
    });
  }
  media.addEventListener("change", apply);
  window.addEventListener("storage", e => { if (e.key === KEY) apply(); });  // zmena v inej karte
  document.addEventListener("click", e => {
    const b = e.target.closest("[data-theme-toggle]");
    if (!b) return;
    const next = MODES[(MODES.indexOf(pref()) + 1) % MODES.length];
    if (next === "system") localStorage.removeItem(KEY); else localStorage.setItem(KEY, next);
    apply();
  });
  apply();
  document.addEventListener("DOMContentLoaded", apply);
})();
