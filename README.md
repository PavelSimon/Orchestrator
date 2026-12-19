# Orchestrator

LAN orchestrátor AI práce – **prvý prototyp (MVP)**.

Server prijme úlohu, plánovač (Claude) ju rozdelí na **etapy** a tie na **tásky**,
každý task pridelí jednému **agentovi** a jednoduchá webová stránka ukazuje stav.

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
| `GET` | `/api/tasks/{id}` | detail úlohy (etapy, tásky, výsledky) |
| `GET` | `/api/agents` | dostupní agenti |
| `GET` | `/` | stavová stránka (obnovuje sa každých 1,5 s) |

## Štruktúra

- `orchestrator/models.py` – Úloha / Etapa / Task, stavy
- `orchestrator/planner.py` – `ClaudePlanner` (štruktúrovaný výstup), `StaticPlanner` (offline)
- `orchestrator/agents.py` – `ClaudeAgent`, `OllamaAgent`, `MockAgent`, register agentov
- `orchestrator/engine.py` – beh: etapy za sebou, tásky v etape paralelne (max 4 naraz)
- `orchestrator/app.py` – FastAPI server
- `orchestrator/static/index.html` – stavová stránka

## Predpoklady a odhady (na potvrdenie)

- **Python + FastAPI**, úlohy sa držia **len v pamäti** (po reštarte zmiznú). Ďalší krok: SQLite.
- Etapy idú **sekvenčne**, tásky v etape **paralelne**; ďalšia etapa dostane výsledky
  predchádzajúcich ako kontext. Ak task zlyhá, celá úloha sa zastaví.
- Claude cez **API** (kľúč alebo `ant auth login`). Použitie predplatného Claude
  (Pro/Max) a Codex/Gemini by išlo cez ich CLI nástroje ako ďalší typ agenta – zatiaľ nie je.
- **Codex, Groq, Gemini** zatiaľ chýbajú; pridajú sa ako ďalšie triedy `Agent`.
- Žiadna autentifikácia – predpokladá sa dôveryhodná LAN.
- Desktop aplikácia a klienti (win11/mac/linux/android) zatiaľ nie sú; webová stránka
  funguje v prehliadači na každom z nich.

## Testy

```bash
pytest
```
