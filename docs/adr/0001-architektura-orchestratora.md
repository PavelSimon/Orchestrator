# ADR 0001: Architektúra LAN orchestrátora AI práce

- **Stav:** Návrh (čaká na posúdenie)
- **Dátum:** 2026-12-19
- **Autor návrhu:** Claude (pre Pavla)

Značky v texte:
- **[ODHAD]** = predpoklad, ktorý som nemal ako overiť. Treba potvrdiť alebo opraviť.
- **[OTÁZKA]** = rozhodnutie, ktoré patrí Pavlovi. Zoznam je aj na konci dokumentu.

---

## 1. Kontext

Chceme aplikáciu, ktorá riadi AI prácu v domácej/firemnej LAN:

- **Server** beží na `mac.local` (macOS).
- **Klienti:** webový prehliadač, desktop (Windows 11, macOS, Linux) a Android.
- **Poskytovatelia modelov:** predplatné Claude, Codex (ChatGPT plán), Groq, Gemini a **lokálne modely v LAN**, ktoré orchestrátor aj spravuje (zapína, sťahuje, vypína).
- **Princíp práce:** orchestrátor dostane úlohu, rozdelí ju na **etapy**, etapy na **tásky** a tásky pridelí agentom (poskytovateľ + model + nástroje).

Repo je zatiaľ prázdne (README + Python `.gitignore`), takže sa neviažeme na nič existujúce.

### Dôležité obmedzenie: predplatné vs. API kľúče

Toto zásadne ovplyvňuje návrh adaptérov, preto to uvádzam hneď na začiatku.

- **Claude (Pro/Max):** Prihlásenie predplatným (OAuth) je podľa [podmienok Claude Code](https://code.claude.com/docs/en/legal-and-compliance) určené na „bežné použitie Claude Code a natívnych aplikácií Anthropic“. Aplikácie tretích strán nesmú ponúkať prihlásenie Claude.ai ani zbierať či ukladať tokeny relácie. Povolené je, aby si používateľ sám prihlásil **nemodifikovaný binárny `claude`** vlastným predplatným. Režim `claude -p` a Agent SDK pri prihlásení plánom čerpajú z limitov predplatného ([support článok](https://support.claude.com/en/articles/15036540-use-claude-agent-sdk-with-your-claude-plan)). Plány Max/Ultra navyše obsahujú mesačné API kredity.
- **Codex (ChatGPT plán):** CLI `codex` sa prihlasuje účtom ChatGPT a má neinteraktívny režim `codex exec` ([dokumentácia](https://developers.openai.com/codex/noninteractive)).
- **Gemini:** `gemini` CLI má headless režim s JSON výstupom ([dokumentácia](https://geminicli.com/docs/cli/headless/)). Alternatívou je Gemini API kľúč.
- **Groq:** iba API kľúč (OpenAI‑kompatibilné API).

**Rozhodnutie:** Predplatné využívame **výhradne cez oficiálne, nemodifikované CLI nástroje** (`claude`, `codex`, `gemini`), ktoré si Pavel na serveri prihlási sám ich vlastným prihlasovacím tokom. Orchestrátor tokeny nikdy nečíta, neukladá ani neposiela ďalej. Všetko ostatné ide cez API kľúče.

**[ODHAD]** Predpokladám, že ide o osobné použitie jedného človeka (jeden účet, vlastné stroje). Ak by systém mal slúžiť viacerým ľuďom, každý by musel mať vlastné prihlásenie alebo API kľúč. Zdieľať jedno predplatné medzi viacerých používateľov podmienky nedovoľujú.

---

## 2. Rozhodnutie v skratke

| Oblasť | Voľba |
|---|---|
| Server | Python 3.12+, **FastAPI** + Uvicorn, asyncio |
| Databáza | **SQLite** (WAL) cez SQLModel/SQLAlchemy + Alembic, neskôr voliteľne PostgreSQL |
| Fronta úloh | vlastný asyncio plánovač nad DB (bez Redis v MVP) |
| Real‑time | **WebSocket** (stream udalostí), REST pre všetko ostatné |
| Frontend | jeden **TypeScript SPA** (SvelteKit alebo React + Vite), servírovaný z FastAPI |
| Desktop | **Tauri 2** obal nad tým istým frontendom (Win/Mac/Linux) |
| Android | najprv **PWA**, neskôr Tauri 2 Android build |
| Objavenie servera | mDNS (`mac.local` + služba `_orchestrator._tcp`) |
| Transport | **HTTPS** s lokálnou CA (Caddy internal CA alebo mkcert) |
| Autentifikácia | párovanie zariadení cez QR kód, potom device token + krátkodobý JWT |
| Tajomstvá | macOS Keychain (knižnica `keyring`), nie v DB |
| Adaptéry | jednotné rozhranie `AgentAdapter`. Typy: CLI (predplatné), API, lokálne (OpenAI‑kompatibilné) |
| Lokálne modely | server volá **Ollama HTTP API** na strojoch v LAN priamo (bez vlastného agenta v MVP) |

---

## 3. Komponenty

```
                 ┌──────────────── LAN ────────────────────────────────────┐
  Prehliadač ──┐ │                                                         │
  Tauri desk ──┼─┼─HTTPS/WSS──►  mac.local: Orchestrator server            │
  Android PWA ─┘ │               ├─ API (FastAPI, REST + WebSocket)         │
                 │               ├─ Planner (úloha → etapy → tásky)         │
                 │               ├─ Scheduler / Router (kto čo robí)        │
                 │               ├─ Adaptéry agentov                        │
                 │               │    ├─ CLI: claude, codex, gemini         │
                 │               │    ├─ API: Groq, Gemini, Anthropic, OpenAI│
                 │               │    └─ Local: OpenAI‑kompat. endpointy    │
                 │               ├─ Workspace manager (git worktree)        │
                 │               ├─ DB (SQLite) + Event log                 │
                 │               └─ Register strojov s modelmi (Node)       │
                 │                      │  HTTP API Ollama (port 11434)      │
                 │      ┌───────────────┴──────────────┐                    │
                 │   PC s GPU: Ollama              iný stroj: Ollama        │
                 └─────────────────────────────────────────────────────────┘
```

### 3.1 Server (mac.local)

Jeden proces FastAPI. Moduly v jednom Python balíku, nie mikroslužby (pre LAN a jedného používateľa by to bola zbytočná réžia).

- **API:** REST pre CRUD (úlohy, agenti, nody, nastavenia) a WebSocket `/ws/events` pre živý stream (stav tásku, výstup agenta po riadkoch, spotreba).
- **Planner:** vezme úlohu a s pomocou plánovacieho modelu (predvolene Claude) vytvorí plán. Plán je **JSON podľa Pydantic schémy**: etapy, tásky, závislosti (DAG), požadované schopnosti (`code`, `long_context`, `fast`, `vision`, `cheap`…) a kritériá prijatia. Nevalidný výstup sa vráti modelu na opravu (max. N pokusov).
- **Scheduler / Router:** spúšťa tásky, ktorých závislosti sú hotové. Agenta vyberá podľa schopností, dostupnosti, zostávajúcej kvóty a ceny. Pravidlá sú v konfigurácii, napr. „kód → Claude, fallback Codex; sumarizácia → Groq; citlivé dáta → iba lokálne“.
- **Workspace manager:** tásky, ktoré menia súbory, dostanú vlastný `git worktree`, aby sa paralelní agenti nebili. Výsledky etapy sa zlučujú až po kontrole.
- **Event log:** každá udalosť (štart, výstup, chyba, spotreba tokenov, schválenie) sa zapíše do tabuľky `events`. Z nej sa dá prehrať priebeh a stavať štatistiky.

### 3.2 Doménový model

Podrobný dátový model (polia, stavy, fronty) je v samostatnom návrhu `docs/data-model.md`. Tu len prehľad, s rovnakými názvami entít:

```
Task (úloha) ─< Stage (etapa) ─< Subtask (tásk) ─< Run (pokus) ─< RunEvent, Artifact
Agent ─> ModelProfile ─> Provider ─> Node            Device / User
```

- **Task** má stav `draft → planned → running → review → done/failed`.
- **Stage** môže mať **schvaľovaciu bránu**: po etape orchestrátor počká na Pavlovo „pokračuj“ (na mobile notifikácia).
- **Subtask** môže mať viac **Run** (retry, alebo ten istý tásk iným agentom na porovnanie).

### 3.3 Adaptéry agentov

Jednotné rozhranie (zjednodušene):

```python
class AgentAdapter(Protocol):
    id: str
    capabilities: set[str]
    async def health(self) -> Health: ...
    async def quota(self) -> Quota | None: ...
    def run(self, subtask: SubtaskSpec, ws: Workspace) -> AsyncIterator[AgentEvent]: ...
    async def cancel(self, run_id: str) -> None: ...
```

`AgentEvent` je normalizovaný typ (`text`, `tool_call`, `file_change`, `usage`, `error`, `done`), aby UI nemuselo poznať jednotlivých poskytovateľov.

| Typ | Poskytovatelia | Ako |
|---|---|---|
| **CLI (predplatné)** | Claude, Codex, Gemini | podproces `claude -p --output-format stream-json`, `codex exec --json`, `gemini -p --output-format stream-json`; parsovanie JSON riadkov; pracovný adresár = worktree |
| **API** | Groq, Gemini API, Anthropic API, OpenAI API | HTTP klienti. **[ODHAD]** Na zjednotenie zvažujem LiteLLM ako knižnicu, ale bez neho je to tiež pár desiatok riadkov na poskytovateľa. |
| **Local** | modely v LAN | Ollama API na strojoch v LAN (adresy v konfigurácii servera). Neskôr aj iné OpenAI‑kompatibilné runtime (llama.cpp server, LM Studio, vLLM). |

Poznámky:
- CLI agenti (`claude`, `codex`, `gemini`) bežia **iba na serveri mac.local**, kde sú prihlásení. (Potvrdené Pavlom 2026-12-19.)
- Pre CLI agentov nastavíme režim oprávnení (napr. povolené nástroje, zákaz siete mimo nutných domén), aby agent nemohol robiť nič mimo svojho worktree.
- **Kvóty:** CLI nástroje nevracajú zostávajúci limit spoľahlivo. Orchestrátor si preto vedie vlastné počítadlo (počet behov a tokeny z `usage` udalostí). Pri chybe „limit reached“ označí agenta ako dočasne nedostupného a router použije fallback.

### 3.4 Lokálne modely

**Rozhodnutie (potvrdené 2026-12-19):** V MVP nebude vlastný Node agent. Server na `mac.local` volá **HTTP API Ollamy** na strojoch v LAN priamo.

- Stroje s modelmi (`Node`) sú v konfigurácii servera: názov, adresa (`http://pc-gpu.local:11434`), voliteľne poznámka o HW.
- Správa modelov ide cez API Ollamy: zoznam modelov (`/api/tags`), načítané modely a ich pamäť (`/api/ps`), stiahnutie (`/api/pull`), zmazanie (`/api/delete`), načítanie a uvoľnenie cez `keep_alive` (0 = uvoľniť).
- Inferencia cez OpenAI‑kompatibilný endpoint Ollamy (`/v1/chat/completions`), takže lokálny adaptér je rovnaký ako API adaptér, len s inou adresou.
- Zdravie: server pravidelne volá `/api/version` a `/api/ps`. Router zohľadní, či je stroj dostupný a či je model už načítaný (studený štart veľkého modelu trvá desiatky sekúnd).
- Na samotnom `mac.local` môže bežať Ollama tiež (Apple Silicon zvládne menšie modely).

**Bezpečnosť:** Ollama nemá vlastnú autentifikáciu. Aby bola dostupná z LAN, musí počúvať na sieťovom rozhraní (`OLLAMA_HOST=0.0.0.0`). Odporúčam na každom stroji firewallom povoliť port 11434 iba z IP adresy `mac.local`, prípadne pred Ollamu dať reverse proxy (Caddy) s tokenom.

**Neskôr (mimo MVP):** Ak bude treba údaje, ktoré API Ollamy nedá (vyťaženie GPU, teplota, voľná VRAM mimo Ollamy) alebo správa iných runtime, pridáme malý Node agent (Python daemon) s párovaním ako pri zariadeniach.

**Doplnené 2026-12-19:** Node agent pribudol pre **relácie Claude Code na ďalších počítačoch** (Pavel ho chce na `hermes.local` a `dealan.local`). Python, len štandardná knižnica, odchádzajúce HTTP so serverom (heartbeat + long-poll príkazov), token uzla vytvorený na stránke Nastavenia (server ukladá len SHA-256). Spúšťa nemodifikované, lokálne prihlásené `claude` (`-p --resume`, nová relácia len v povolených priečinkoch). Úlohy z plánovača sa na uzly zatiaľ neposielajú. TLS a párovanie cez QR ostávajú na neskôr.

**[OTÁZKA]** Ktoré stroje v LAN majú GPU a aké? Beží už na nich Ollama?

### 3.5 Klienti

- **Jeden frontend** (TypeScript SPA). Server ho servíruje na `https://mac.local:8443/`, takže web funguje hneď bez inštalácie.
- **Desktop = Tauri 2:** natívne okno, ikona v tray, systémové notifikácie, auto‑štart. Malé binárky, používa systémový WebView. Rovnaký kód ako web.
  - Na `mac.local` môže Tauri appka slúžiť aj ako „ovládací panel servera“ (spustiť/zastaviť server, logy). **[ODHAD]** Takto chápem „desktop aplikácia na serveri mac.local“. Server samotný ale pobeží ako služba `launchd`, aby fungoval aj bez prihláseného používateľa.
- **Android:** v MVP **PWA** (inštalovateľná z prehliadača, push notifikácie cez Web Push). PWA vyžaduje HTTPS s dôveryhodným certifikátom, preto je lokálna CA povinná. Ak bude treba natívne veci (napr. widget, spoľahlivejšie notifikácie na pozadí), pridáme Tauri 2 Android build z toho istého kódu.
- **Objavenie servera:** desktop a Android skúsia `mac.local` cez mDNS. Android má s `.local` niekedy problémy, preto párovací QR kód obsahuje aj IP adresu ako zálohu.

**[OTÁZKA]** Preferuješ Svelte alebo React? Ak nemáš preferenciu, odporúčam **SvelteKit** (menej kódu, rýchly). React má väčší ekosystém komponentov.

### 3.6 Spojenie, autentifikácia a bezpečnosť

Aj v LAN predpokladáme, že sieť nie je úplne dôveryhodná (hostia na Wi‑Fi, IoT zariadenia). Agenti majú prístup k predplatným a vedia spúšťať kód, preto:

1. **HTTPS všade.** Server má lokálnu CA (Caddy `tls internal` alebo mkcert). Koreňový certifikát sa raz nainštaluje na každé zariadenie (na Androide cez nastavenia, na desktope ho vie pridať Tauri inštalátor).
2. **Párovanie zariadení:** v admin UI na serveri sa vygeneruje QR kód s jednorazovým kódom (platnosť 5 min), adresou servera a odtlačkom CA. Zariadenie ho naskenuje alebo opíše kód a dostane:
   - **device token** (dlhodobý, odvolateľný, uložený v Keychain/Keystore na zariadení),
   - z neho si pýta **krátkodobý JWT** (15 min) na API a WebSocket.
3. **Používatelia:** v MVP jeden admin účet (heslo + voliteľne passkey). **[OTÁZKA]** Budú systém používať aj iní ľudia v LAN? Ak áno, pridáme roly (admin / user / viewer).
4. **Stroje s Ollamou** sa nepárujú (MVP). Prístup k nim obmedzuje firewall, viď 3.4.
5. **Tajomstvá** (API kľúče Groq, Gemini atď.) sú v macOS Keychain. DB obsahuje iba odkaz na položku.
6. **Prístup zvonka** (mimo LAN) v MVP nie je. Ak bude treba, odporúčam Tailscale namiesto otvárania portov.

---

## 4. Štruktúra repozitára (návrh)

```
orchestrator/
├─ server/                 # Python balík (uv projekt)
│  ├─ orchestrator/
│  │  ├─ api/              # FastAPI routery, WebSocket
│  │  ├─ core/             # doménový model, stavy, event log
│  │  ├─ planner/
│  │  ├─ scheduler/
│  │  ├─ adapters/         # cli/, api/, local/
│  │  ├─ nodes/            # register strojov, klient Ollama API
│  │  ├─ workspace/
│  │  └─ auth/
│  ├─ migrations/
│  └─ tests/
├─ web/                    # TypeScript SPA
├─ desktop/                # Tauri 2 (src-tauri), načíta web/
├─ docs/adr/
└─ deploy/                 # launchd plist, Caddyfile, skripty
```

Python nástroje: **uv** (správa závislostí), **ruff**, **pytest**, **mypy/pyright**.

---

## 5. Postup (etapy vývoja)

1. **MVP jadro:** FastAPI server, SQLite, doménový model, jeden CLI adaptér (Claude) a jeden API adaptér (Groq), jednoduchý planner, web UI so zoznamom úloh a živým výstupom. Bez autentifikácie, iba `localhost`.
2. **LAN a bezpečnosť:** HTTPS s lokálnou CA, párovanie zariadení, JWT, PWA na Androide.
3. **Ďalší poskytovatelia:** Codex, Gemini (CLI aj API), router s fallbackmi a počítadlom kvót.
4. **Lokálne modely:** klient Ollama API, register strojov, správa modelov v UI.
5. **Desktop:** Tauri 2 build pre Win/Mac/Linux, tray, notifikácie.
6. **Pokročilé:** schvaľovacie brány, porovnávanie výstupov viacerých agentov, šablóny úloh, štatistiky nákladov.

---

## 6. Zvážené alternatívy

- **Electron namiesto Tauri:** jednoduchší pre čisto JS tím, ale binárky okolo 100 MB+ a vyššia spotreba RAM. Tauri 2 navyše pokrýva Android. Zamietnuté.
- **Flutter pre všetkých klientov:** jeden kód pre mobil aj desktop, ale web je slabší a UI by sa písalo dvakrát (web + Flutter). Zamietnuté.
- **Node.js/TypeScript server:** jeden jazyk s frontendom a Claude Agent SDK je dostupné aj v TS. Python sme zvolili, pretože repo je už pripravené pre Python a ekosystém okolo lokálnych modelov je v Pythone silnejší. **[ODHAD]** Ak by si chcel jeden jazyk všade, TS server je rovnocenná voľba.
- **Redis/Celery fronta:** zbytočná pre jeden server a desiatky paralelných táskov. Pridáme až pri potrebe.
- **Volať Claude/Codex priamo cez neoficiálne API s tokenmi predplatného:** v rozpore s podmienkami poskytovateľov a hrozí zablokovanie účtu. Zamietnuté.
- **Existujúce frameworky (LangGraph, CrewAI, AutoGen):** dali by sa použiť na planner, ale väčšina hodnoty projektu je v správe poskytovateľov, kvót, LAN a UI, čo frameworky neriešia. Začneme vlastným jednoduchým DAG plánovačom. Rozhodnutie môžeme prehodnotiť.

---

## 7. Dôsledky

**Pozitívne**
- Jeden frontend pre web, desktop aj Android.
- Predplatné sa využíva v súlade s podmienkami (oficiálne CLI, vlastné prihlásenie).
- Jednoduché nasadenie: jeden Python proces + SQLite na `mac.local`.

**Negatívne / riziká**
- Výstupné formáty CLI nástrojov sa menia s ich verziami. Adaptéry treba testovať a verzie CLI pripnúť.
- Limity predplatného nie sú programovo zistiteľné, router odhaduje.
- Lokálna CA si vyžaduje jednorazové nastavenie na každom zariadení.
- Podmienky poskytovateľov sa môžu meniť. Pri každej väčšej zmene ich treba znova skontrolovať.

---

## 8. Otvorené otázky pre Pavla

1. Bude systém používať iba Pavel, alebo aj ďalší ľudia v LAN?
2. Ktoré stroje v LAN majú GPU (typ, VRAM) a aký runtime na nich beží (Ollama, LM Studio…)?
3. Je `mac.local` Apple Silicon? Koľko RAM? (rozhoduje, či tam pobežia aj lokálne modely)
4. Frontend: SvelteKit (odporúčam) alebo React?
5. Má mať Android v prvej verzii natívnu appku, alebo stačí PWA?
6. Na aký druh úloh bude orchestrátor primárne slúžiť? Programovanie v git repozitároch, písanie textov, analýzy dát? (ovplyvní workspace manager a nástroje agentov)
7. Má byť prístup aj zvonka (mimo LAN), napr. cez Tailscale?
8. Ktoré predplatné/API presne máš? (Claude Pro/Max/Ultra, ChatGPT Plus/Pro, Google AI Pro, Groq API kľúč)
