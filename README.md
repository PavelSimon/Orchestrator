# Orchestrator

LAN orchestrátor AI práce – **prvý prototyp (MVP)**.

Server prijme úlohu, plánovač (Claude) ju rozdelí na **etapy** a tie na **tásky**,
každý task pridelí jednému **agentovi** a jednoduchá webová stránka ukazuje stav.
Doménový model zodpovedá návrhu `docs/data-model.md` (Task → Stage → Subtask → Run,
Node) a ADR 0001; stav sa ukladá do **SQLite**.

```
Úloha ──► Plánovač (Claude) ──► Etapa 1 ─┬─ Task → agent A   (paralelne)
                                         └─ Task → agent B
                              ──► Etapa 2 ─── Task → agent …  (dostane výsledky etapy 1)
```

## Spustenie

```bash
uv venv && uv pip install -e ".[dev]"     # alebo: pip install -e ".[dev]"
cp .env.example .env                      # osobná konfigurácia, git ju ignoruje
python -m orchestrator                    # http://127.0.0.1:8000
```

Všetko osobné (token, kľúče, adresy strojov, zoznam modelov, cesta k databáze)
patrí do `.env`. Premenné prostredia majú prednosť; iný súbor zvolíš cez `ORCH_ENV_FILE`.

Bez Claude a Ollamy beží v **offline režime**: šablónový plánovač + dvaja testovací
agenti (`mock-a`, `mock-b`). Takto si overíš UI a tok bez nákladov.

### Prístup z LAN

Predvolene server počúva len na `127.0.0.1`. Pre ostatné stroje v sieti nastav v `.env`:

```bash
ORCH_HOST=0.0.0.0
ORCH_API_TOKEN=<python3 -c 'import secrets; print(secrets.token_urlsafe(32))'>
```

Bez prihlásenia ani tokenu server na inej adrese ako localhost odmietne štart (výnimka len cez
`ORCH_ALLOW_NO_AUTH=1`). API volania a skripty posielajú hlavičku `Authorization: Bearer <token>`.

### Prihlásenie do webu (meno a heslo)

Na serveri, v priečinku repa, spusti:

```bash
.venv/bin/python -m orchestrator set-password
launchctl kickstart -k gui/$(id -u)/local.orchestrator   # reštart služby
```

Príkaz vypýta meno a heslo (heslo sa nezobrazuje, aspoň 10 znakov) a do `.env` zapíše
`ORCH_AUTH_USER`, `ORCH_AUTH_PASSWORD_HASH` (scrypt so soľou) a `ORCH_SESSION_SECRET`.
Heslo samotné sa nikde neukladá a z hashu sa nedá získať späť; zabudnuté heslo
jednoducho nastavíš znova tým istým príkazom (zmena odhlási všetky prehliadače).

Web potom pustí len prihláseného používateľa (stránka `/login`, *Odhlásiť* v menu).
Relácia je podpísané HttpOnly cookie platné 30 dní (`ORCH_SESSION_DAYS`); zápisy z cudzích
stránok server odmieta (kontrola `Origin`), po 8 chybných pokusoch za 5 minút sa prihlásenie
z danej adresy dočasne zablokuje. `ORCH_API_TOKEN` naďalej platí pre API, skripty a starší
spôsob v prehliadači (`http://<server>:8000/#token=...`). Node agenti majú vlastné tokeny.

Prepínač režimu zobrazenia (systém / svetlý / tmavý) je v hornej lište; voľba sa pamätá
v prehliadači.

### Claude

`ORCH_CLAUDE_BACKEND` vyberá, ako sa volá Claude:

| Hodnota | Čo robí | Platí sa |
|---|---|---|
| `cli` | spúšťa prihlásené `claude` CLI (Claude Code) v režime `claude -p` | tvoje predplatné |
| `api` | Claude API cez SDK, potrebuje `ANTHROPIC_API_KEY` | podľa spotreby |
| `off` | bez Claude | – |

Pri `cli` sa raz prihlás sám: `claude auth login`. Orchestrátor používa len oficiálne,
nemodifikované CLI a prihlasovacie údaje nikdy nečíta ani neukladá. CLI spúšťa izolovane:
prázdny dočasný priečinok, žiadne nástroje (`--tools ""`), žiadne MCP servery ani
používateľské nastavenia, bez ukladania relácie, zadanie cez stdin a s minimálnym
prostredím, v ktorom chýbajú kľúče aj token servera. Telemetria, hlásenie chýb a
automatické aktualizácie CLI sú vypnuté (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`).

Plánovač aj agent používajú `claude-opus-5-5` (zmena cez `ORCH_CLAUDE_MODEL`).

### Lokálne modely v LAN (Ollama)

```bash
ORCH_OLLAMA_URL=http://localhost:11434
ORCH_OLLAMA_MODELS=llama3.2,qwen2.5-coder     # alebo "auto"
```

Každý model sa zaregistruje ako agent `ollama:<model>`. `auto` vezme všetky lokálne
chatovacie modely. Modely `:cloud` (bežia na ollama.com, zadanie by opustilo LAN)
sa vynechávajú, kým nenastavíš `ORCH_OLLAMA_ALLOW_CLOUD=1`.

### Stránka Nastavenia

Na `http://<server>:8000/#/nastavenia` sa dá za behu (bez reštartu) meniť:

- **Prihlásenie predplatného** – stav `claude`, `codex` a `gemini` CLI na serveri
  (nainštalované, verzia, prihlásené, typ predplatného). Tlačidlo *Prihlásiť* otvorí
  okno Terminálu **na serveri** s oficiálnym príkazom (`claude auth login`, `codex login`,
  `gemini`). Prihlásenie prebehne celé v CLI; orchestrátor kód, odkaz ani token nevidí.
  Na macOS sa otvára `Terminal.app` cez dočasný `.command` súbor (netreba povolenie
  Automation), na Linuxe dostupný terminál, ak má server grafické prostredie. Inak
  stránka ukáže príkaz na spustenie cez SSH.
- **Claude** – spôsob volania (`cli` / `api` / `off`), model, časový limit, API kľúč.
- **Ollama** – zoznam hostov v LAN, test spojenia, výber modelov (všetky / vybrané),
  povolenie `:cloud` modelov.
- **Agenti** – zapnutie a vypnutie jednotlivých agentov.
- **Ďalší provideri** – kľúče pre Groq a Gemini (adaptéry zatiaľ chýbajú).
- **Beh úloh** – počet súbežných táskov a pokusov na tásk.
- Len na čítanie: adresa, port, token, cesta ku konfigurácii a databáze (menia sa v `.env`).

Hodnoty z webu sa ukladajú do databázy (tabuľka `settings`) a majú prednosť pred `.env`;
pri každej je vidno, odkiaľ pochádza, a dá sa vrátiť na hodnotu z `.env`. API kľúče sú
v tabuľke `secrets`, API ich nikdy nevracia (len „nastavený / nenastavený“) a súbor
databázy má práva `0600`. Databázu preto drž mimo repa (`ORCH_DB_URL`), git ju ignoruje.

### Konverzácie (trvalý rozhovor s orchestrátorom)

`#/konverzacie` je dlhodobý rozhovor ako v Claude Code alebo Claude Desktop: neuzavrie sa po jednej
odpovedi, pamätá si celý priebeh a pokračuje aj po reštarte servera. Pamäť drží **relácia `claude` CLI**
orchestrátora (prvá správa `--session-id`, ďalšie `--resume`) v stálom priečinku konverzácie
(`ORCH_CONVERSATIONS_DIR`, predvolene `~/.local/share/orchestrator/conversations/<id>`). Tú istú reláciu
otvoríš aj v termináli na serveri (príkaz je v hlavičke konverzácie).

Claude tu robí **orchestrátora**. Pri každej správe vráti štruktúrované rozhodnutie:

- **odpovie sám** – krátke veci, kontext konverzácie, rozhodovanie, náročné uvažovanie, alebo
- **deleguje** 1 až N samostatných táskov lacnejším vykonávateľom: lokálne modely (Ollama),
  slabší Claude (`claude:sonnet-5-5`, `claude:haiku-5-5`), Codex CLI. Tásky bežia paralelne cez engine
  (pokusy, retry), výsledky dostane späť orchestrátor, skontroluje ich a napíše odpoveď.

Pri každej správe je vidno, kto ju vybavil a prečo (dôvod od orchestrátora, zoznam táskov, tokeny,
odkaz do Úloh). Každý ťah je úloha v Úlohách, takže spotreba orchestrátora aj vykonávateľov je v Štatistikách.

V **Nastaveniach › Konverzácie a smerovanie** sa mení model orchestrátora, slabšie modely Claude,
Codex, pravidlá smerovania (text, ktorý orchestrátor dostane pri každej správe, takže zmena platí hneď
aj v starších konverzáciách), počet táskov na ťah, zhrnutie výsledkov a ktorým vykonávateľom smie
orchestrátor zadávať prácu. Bez Claude cez CLI konverzácie fungujú v núdzovom režime: všetko ide na
prvý lokálny model s posledným pár správami ako kontextom.

**Konverzácia v relácii Claude Code.** Na stránke Relácie tlačidlo *Pokračovať v konverzácii*
(na serveri aj na počítači s Node agentom) otvorí konverzáciu naviazanú na tú reláciu; k jednej relácii
je vždy tá istá konverzácia. Orchestrátorom je vtedy samotná relácia: každá správa spustí
`claude -p --resume <id> --json-schema …` v jej priečinku, takže pracuje so súbormi a pamätá si všetko
doterajšie. Jednoduchšie časti môže zadať lacnejším modelom a ich výsledky potom sama zapracuje.
História relácie spred konverzácie je zobrazená nad správami. *Začať konverzáciu* pri novej relácii
na uzle spustí `claude -p` v zvolenom priečinku. Každé pokračovanie relácie je krok v Úlohách
(ako doteraz), delegované tásky majú vlastnú úlohu. Štruktúrované rozhodnutie na uzle vyžaduje Node agenta
0.2.0+ (aktualizácia = inštalačný príkaz bez tokenu); starší agent funguje, rozhodnutie sa len číta z textu.

Obmedzenia (zatiaľ): samostatná konverzácia (bez relácie) len píše text; novú reláciu na serveri
(bez Node agenta) zatiaľ začať nejde; Claude API (kľúč) ako orchestrátor konverzácií nie je.

### Štatistiky

`#/statistiky` ukazuje spotrebu za deň, 7 dní, 30 dní alebo celé obdobie. Sú tam súčty tokenov
(vstup, výstup, cache), „API ekvivalent“ ceny, rozdelenie podľa providera a modelu, graf po dňoch
a najnáročnejšie úlohy. Pri každom tásku a pri plánovaní je pás kontextu ako v Claude appke
(koľko % kontextového okna volanie zabralo).

Stav limitov predplatného (5-hodinový a týždenný) berie orchestrátor z udalostí `rate_limit_event`,
ktoré claude CLI posiela pri `--output-format stream-json`. Drží ho len v pamäti, takže po reštarte
servera sa zobrazí až po prvom volaní Claude.
### Stránka Relácie (Claude Code na serveri)

Na `http://<server>:8000/#/relacie` je prehľad relácií Claude Code, ktoré bežia alebo
bežali na serveri pod tým istým účtom ako orchestrátor: priečinok projektu, názov alebo
prvé zadanie, posledná aktivita, stav (*pracuje* / *otvorená* / *neaktívna*) a spotreba
tokenov (vrátane cache a podagentov). Stránka sa obnovuje každých 5 s. V detaile relácie je
história (posledných 40 zadaní a odpovedí) a pri neaktívnej relácii tlačidlo **Pokračovať**.

Server iba číta lokálne súbory `~/.claude/projects/*/*.jsonl`; dáta neodchádzajú mimo
server, nikam sa neukladajú a zadania sa skracujú na 200 znakov. Nastavenia v `.env`:

| Premenná | Predvolene | Význam |
|---|---|---|
| `ORCH_CLAUDE_SESSIONS` | `1` | `0` stránku aj API vypne |
| `ORCH_CLAUDE_PROJECTS_DIR` | `$CLAUDE_CONFIG_DIR/projects` alebo `~/.claude/projects` | odkiaľ čítať |
| `ORCH_CLAUDE_ACTIVE_SECONDS` | `120` | zápis za posledných N s = *pracuje* |

Formát týchto súborov Claude Code oficiálne nedokumentuje, preto je čítanie zhovievavé
a odhady sú v kóde označené `GUESS` (napr. názov z `/rename`, podagenti v podpriečinku
`subagents/`, register bežiacich procesov v `~/.claude/sessions/`). Relácie, ktoré spúšťa
sám orchestrátor (`claude -p` bez ukladania relácie), sa tu neukážu. Zo zobrazených zadaní
sa odstraňujú interné obaly (`<system-reminder>`, udalosti vzdialených relácií a pod.).

**Pokračovať z webu.** Pri relácii, ktorej proces `claude` nebeží (stav *neaktívna*), možno
poslať nové zadanie. Server spustí nemodifikované `claude -p --resume <id>` v priečinku
projektu relácie, odpoveď a použité nástroje ukazuje priebežne na webe a Claude Code ju
zapíše do tej istej relácie, takže sa dá ďalej otvoriť aj v termináli (`claude --resume`).
Relácia otvorená v termináli alebo appke sa z webu nedá ovládať (dva procesy by zapisovali
do jedného súboru). V `-p` režime sa nikto nemá koho opýtať na povolenie, takže nástroje,
ktoré nie sú povolené v `settings.json` Claude Code, sa odmietnu a web ich vypíše; voliteľne
režim *acceptEdits* (úpravy súborov bez pýtania). Vypnutie: `ORCH_CLAUDE_RESUME=0`, časový
limit `ORCH_CLAUDE_RESUME_TIMEOUT` (predvolene 3600 s).

Každé pokračovanie (na serveri aj na počítači s Node agentom) a každá nová relácia na uzle
sa zapíše aj ako **úloha** na stránku Úlohy a na Dashboard: stav, čas, počítač, odpoveď,
tokeny (počítajú sa aj do Štatistík) a odkaz `#/relacie/<server|id uzla>/<id relácie>`
späť na reláciu (`orchestrator/session_tasks.py`).

### Ďalšie počítače v LAN (Node agent)

Relácie Claude Code na inom počítači (napr. `hermes.local`) uvidíš a ovládaš cez **Node
agenta**: malý proces na tom počítači, ktorý sa sám pripája na server (len odchádzajúce
HTTP, na počítači sa neotvára žiadny port), každých 10 s ohlási svoje relácie a cez dlhé
dotazovanie preberá príkazy. Na stránke Relácie je potom prepínač počítača; na uzle sa
dá pokračovať v neaktívnej relácii (`claude -p --resume`) a spustiť novú reláciu
(`claude -p`) v povolenom priečinku. Claude Code na uzle beží **nemodifikované a prihlásené
lokálne** (`claude auth login` na tom počítači), agent tokeny Claude nečíta.

1. Na serveri: **Nastavenia > Počítače v LAN**, zadaj meno počítača a *Pridať počítač*.
   Ukáže sa (len raz) token a príkaz.
2. Na počítači, pod účtom s prihláseným `claude` (macOS aj Linux):
   ```bash
   curl -fsSL http://mac.local:8000/node/install.sh | sh -s -- http://mac.local:8000 <TOKEN>
   ```
   Inštalátor nájde Python 3.11+ (prípadne cez `uv`), stiahne zo servera moduly agenta
   (len štandardná knižnica, žiadny pip) do `~/.local/share/orchestrator-node`, zapíše
   `~/.config/orchestrator-node/env` (práva 600), overí spojenie a spustí službu
   (macOS LaunchAgent `local.orchestrator-node`, Linux `systemd --user`).
   Aktualizácia: ten istý príkaz bez tokenu. Odinštalovanie: `... | sh -s -- uninstall`.

Konfigurácia agenta (`~/.config/orchestrator-node/env`):

| Premenná | Význam |
|---|---|
| `ORCH_SERVER_URL`, `ORCH_NODE_TOKEN` | server a token uzla |
| `ORCH_NODE_WORKDIRS` | priečinky pre nové relácie (oddelené `:`), predvolene domovský; `-` nové relácie zakáže |
| `ORCH_CLAUDE_BIN` | cesta k `claude` (inštalátor ju doplní) |
| `ORCH_NODE_NAME` | zobrazované meno (predvolene hostname) |
| `ORCH_NODE_ALLOW_REMOTE` | `1` povolí server mimo LAN; inak agent odmietne adresu, ktorá nie je súkromná |

Server drží relácie a úlohy uzlov len v pamäti; do databázy ide iba záznam uzla a SHA-256
tokenu. *Odpojiť* v Nastaveniach token zneplatní. Spojenie je zatiaľ HTTP v LAN (TLS a
párovanie cez QR podľa ADR 0001 prídu neskôr).

### Trvalý beh na macOS (launchd)

```bash
scripts/install-launchd.sh             # nainštaluje a spustí službu (LaunchAgent)
scripts/install-launchd.sh uninstall   # zastaví a odstráni
```

Skript vytvorí `~/Library/LaunchAgents/local.orchestrator.plist` zo šablóny
`deploy/macos/orchestrator.plist.template` a logy píše do `~/Library/Logs/Orchestrator/`.
Služba beží pod tvojím účtom, preto vidí prihlásenie `claude` CLI; po reštarte Macu
sa spustí po prihlásení používateľa (zapni automatické prihlásenie, ak má bežať hneď).

### Súkromie

- Orchestrátor sám neposiela žiadnu telemetriu. Von idú len volania providerov,
  ktoré zapneš (Claude CLI/API, Ollama na adrese, ktorú zadáš).
- `/docs` (Swagger načítava JavaScript z CDN) je vypnuté; zapne ho `ORCH_API_DOCS=1`.
- Databáza, `.env`, logy a vygenerovaný plist sú v `.gitignore`.

## API

| Metóda | Cesta | Popis |
|---|---|---|
| `POST` | `/api/tasks` | `{"prompt": "..."}` – vytvorí úlohu a spustí ju na pozadí |
| `GET` | `/api/tasks` | zoznam úloh so stavom |
| `GET` | `/api/tasks/{id}` | detail úlohy (etapy, tásky, pokusy, výsledky) |
| `GET` | `/api/runs/{id}/events` | log udalostí jedného pokusu |
| `GET` | `/api/agents` | dostupní agenti |
| `GET` | `/api/nodes` | uzly v LAN (server + stroje s lokálnymi modelmi) |
| `POST` | `/api/nodes/heartbeat` | uzol sa ohlási (hostname, os, gpu, runtimes) |
| `GET` / `PUT` | `/api/settings` | platné nastavenia, ich zdroj a agenti / zmena (len menené kľúče) |
| `DELETE` | `/api/settings/{kľúč}` | vráti nastavenie na hodnotu z `.env` |
| `PUT` | `/api/secrets/{názov}` | `{"value": "..."}` uloží kľúč, prázdna hodnota ho zmaže |
| `GET` | `/api/ollama/probe?url=` | otestuje Ollama host a vráti jeho modely |
| `GET` | `/api/stats?days=30&tz_offset=60` | spotreba podľa providera, modelu, dňa a úlohy, limity |
| `GET` | `/api/cli`, `/api/cli/{nástroj}` | stav CLI (claude, codex, gemini) |
| `POST` | `/api/cli/{nástroj}/login` | otvorí na serveri Terminál s prihlásením do CLI |
| `GET` | `/api/claude-sessions?limit=50` | relácie Claude Code na serveri |
| `GET` | `/api/claude-sessions/{id}/history?limit=40` | posledné zadania a odpovede relácie |
| `POST` | `/api/claude-sessions/{id}/resume` | `{"prompt", "permission_mode"}` pokračuje v neaktívnej relácii |
| `GET` | `/api/claude-sessions/{id}/resume` | stav a výstup posledného pokračovania |
| `POST` | `/api/claude-sessions/{id}/resume/stop` | zastaví bežiace pokračovanie |
| `POST` | `/api/nodes/enroll` | `{"hostname"}` vytvorí token Node agenta (ukáže sa raz) |
| `DELETE` | `/api/nodes/{id}/token` | odpojí Node agenta (zneplatní token) |
| `GET` | `/api/nodes/{id}/claude-sessions` … | to isté ako `/api/claude-sessions…`, ale na uzle (história, resume, stop) |
| `GET` / `POST` | `/api/nodes/{id}/runs` | nové relácie na uzle / `{"cwd", "prompt", "permission_mode"}` spustí novú |
| `POST` | `/api/agent/heartbeat`, `/api/agent/jobs`, `GET /api/agent/commands` | len pre Node agenta (token uzla) |
| `GET` | `/node/install.sh`, `/node/agent.tar.gz` | inštalátor a moduly agenta (verejný kód, bez tajomstiev) |
| `GET` / `POST` | `/api/conversations` | zoznam konverzácií (`?archived=true`) / `{"title", "model", "message"}` nová, `{"session": {"node", "sid" alebo "cwd"}, "permission_mode"}` v relácii Claude Code |
| `GET` | `/api/conversations/{id}?after=0` | konverzácia a jej správy od poradia `after` |
| `PATCH` / `DELETE` | `/api/conversations/{id}` | `{"title", "model", "archived"}` / zmazanie |
| `POST` | `/api/conversations/{id}/messages` | `{"text"}` nová správa, orchestrátor odpovie na pozadí |
| `POST` | `/api/conversations/{id}/stop` | zastaví rozpracovaný ťah |
| `GET` | `/` | stavová stránka (obnovuje sa každých 1,5 s), `#/relacie` = Relácie, `#/nastavenia` = Nastavenia |

## Štruktúra

- `orchestrator/config.py` – načítanie `.env`, token, bezpečné predvolby
- `orchestrator/auth.py` – prihlásenie menom a heslom (scrypt hash, podpísané cookie), príkaz `set-password`
- `orchestrator/claude_cli.py` – izolované volanie prihláseného `claude` CLI
- `orchestrator/models.py` – tabuľky Task, Stage, Subtask, Run, RunEvent, Node a ich stavy
- `orchestrator/schemas.py` – výstup plánovača a odpovede API
- `orchestrator/db.py` – SQLite (WAL) cez SQLAlchemy 2
- `orchestrator/planner.py` – `ClaudePlanner` / `ClaudeCLIPlanner` (štruktúrovaný výstup), `StaticPlanner` (offline)
- `orchestrator/agents.py` – `ClaudeAgent`, `ClaudeCLIAgent`, `OllamaAgent`, `MockAgent`, normalizované chyby
- `orchestrator/settings.py` – nastavenia z webu nad `.env`, tajomstvá
- `orchestrator/cli_tools.py` – stav a prihlásenie CLI nástrojov (Terminál na serveri)
- `orchestrator/stats.py` – agregácia spotreby pre `/api/stats`
- `orchestrator/claude_sessions.py` – prehľad relácií Claude Code, `claude_resume.py` – história a pokračovanie
- `orchestrator/claude_sessions.py` – prehľad lokálnych relácií Claude Code (`~/.claude/projects`)
- `orchestrator/conversations.py` – trvalé konverzácie, orchestrátor (`CLIRouter`) a smerovanie na vykonávateľov
- `orchestrator/nodes.py` – register uzlov
- `orchestrator/node_hub.py` – spojenie s Node agentmi (tokeny, príkazy, stav v pamäti)
- `orchestrator/node_agent.py` – Node agent (len štandardná knižnica), `node_install.sh` – jeho inštalátor
- `orchestrator/engine.py` – beh: etapy za sebou, tásky v etape paralelne (max 4 naraz),
  každý pokus je samostatný Run, opakovanie až 3× s exponenciálnym odkladom
- `orchestrator/app.py` – FastAPI server
- `orchestrator/static/index.html` – stavová stránka, `settings.js` / `settings.css` – Nastavenia, `sessions.js` – Relácie

## Predpoklady a odhady (na potvrdenie)

- **Python + FastAPI + SQLite**. Tabuľky sa zatiaľ vytvárajú priamo, Alembic príde s prvou zmenou schémy.
  ID sú uuid4, nie ULID.
- Etapy idú **sekvenčne**, tásky v etape **paralelne**; ďalšia etapa dostane výsledky
  predchádzajúcich ako kontext. Ak task zlyhá aj po opakovaniach, celá úloha sa zastaví.
- Chyby `auth`, `invalid_request` a `refusal` sa neopakujú; `rate_limited`, `timeout`,
  `provider_down` a neznáme chyby áno.
- Po reštarte servera sa rozbehnuté úlohy označia ako zlyhané („Prerušené reštartom servera“),
  pokračovanie zatiaľ nie je.
- Plán sa zatiaľ **neschvaľuje** (`plan_approval=auto`); stav `awaiting_approval` existuje, ale nepoužíva sa.
- Agenti, provideri a modely sú zatiaľ v kóde (z premenných prostredia), nie v DB.
  Chýba aj Artifact, fronty `queue_items`, závislosti táskov v etape a výber agenta podľa schopností.
- Uzly s Ollamou sa zaregistrujú podľa `ORCH_OLLAMA_URL`; skutočný Node agent s heartbeatom ešte nie je,
  endpoint `/api/nodes/heartbeat` je preň pripravený.
- Claude cez **API** (kľúč alebo `ant auth login`). Použitie predplatného Claude
  (Pro/Max) a Codex/Gemini by išlo cez ich CLI nástroje ako ďalší typ agenta – zatiaľ nie je.
- **Codex** je agent cez `codex exec --json` (sandbox len na čítanie, `--ephemeral`); tvar jeho JSONL
  udalostí je podľa dokumentácie, na mac.local zatiaľ neoverený. **Groq, Gemini** zatiaľ chýbajú.
- Konverzácie: štruktúrovaný výstup (`--json-schema`) spolu s `--resume` a predvolené pravidlá smerovania
  sú odhad, overí sa až na skutočnom CLI.
- Žiadna autentifikácia – predpokladá sa dôveryhodná LAN (párovanie a HTTPS sú v ADR etapa 2).
- Štruktúra repa (`server/`, `web/`, `desktop/` podľa ADR) sa zavedie, keď príde TypeScript frontend.
- Desktop aplikácia a klienti (win11/mac/linux/android) zatiaľ nie sú; webová stránka
  funguje v prehliadači na každom z nich.

## Testy

```bash
pytest
```

## Licencia

MIT, pozri [LICENSE](LICENSE).
