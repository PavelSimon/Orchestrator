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
python -m orchestrator                    # http://<server>:8000  (počúva na 0.0.0.0)
```

Databáza je `orchestrator.db` v aktuálnom priečinku (zmena cez `ORCH_DB_URL`,
napr. `sqlite:////var/lib/orchestrator/orch.db`).

Bez kľúčov beží v **offline režime**: šablónový plánovač + dvaja testovací agenti
(`mock-a`, `mock-b`). Takto si overíš UI a tok bez nákladov.

### Claude

```bash
ant auth login            # alebo: export ANTHROPIC_API_KEY=...
ORCH_USE_CLAUDE=1 python -m orchestrator    # pri ant auth login
```

Plánovač aj agent používajú `claude-opus-5-5` (zmena cez `ORCH_CLAUDE_MODEL`).
Je zapnutý serverový *fallback*: ak Claude požiadavku odmietne, API ju zopakuje
na záložnom modeli.

### Lokálne modely v LAN (Ollama)

```bash
ORCH_OLLAMA_URL=http://mac.local:11434 ORCH_OLLAMA_MODELS=llama3.2,qwen2.5-coder python -m orchestrator
```

Každý model sa zaregistruje ako agent `ollama:<model>` a plánovač mu môže
prideľovať tásky.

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
| `GET` | `/` | stavová stránka (obnovuje sa každých 1,5 s) |

## Štruktúra

- `orchestrator/models.py` – tabuľky Task, Stage, Subtask, Run, RunEvent, Node a ich stavy
- `orchestrator/schemas.py` – výstup plánovača a odpovede API
- `orchestrator/db.py` – SQLite (WAL) cez SQLAlchemy 2
- `orchestrator/planner.py` – `ClaudePlanner` (štruktúrovaný výstup), `StaticPlanner` (offline)
- `orchestrator/agents.py` – `ClaudeAgent`, `OllamaAgent`, `MockAgent`, normalizované chyby
- `orchestrator/nodes.py` – register uzlov
- `orchestrator/engine.py` – beh: etapy za sebou, tásky v etape paralelne (max 4 naraz),
  každý pokus je samostatný Run, opakovanie až 3× s exponenciálnym odkladom
- `orchestrator/app.py` – FastAPI server
- `orchestrator/static/index.html` – stavová stránka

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
- **Codex, Groq, Gemini** zatiaľ chýbajú; pridajú sa ako ďalšie triedy `Agent`.
- Žiadna autentifikácia – predpokladá sa dôveryhodná LAN (párovanie a HTTPS sú v ADR etapa 2).
- Štruktúra repa (`server/`, `web/`, `desktop/` podľa ADR) sa zavedie, keď príde TypeScript frontend.
- Desktop aplikácia a klienti (win11/mac/linux/android) zatiaľ nie sú; webová stránka
  funguje v prehliadači na každom z nich.

## Testy

```bash
pytest
```
