# Návrh dátového modelu: úlohy, agenti a provideri

> Stav: **návrh na pripomienkovanie** (v0.1, 2026-12-19)
> Značka **[ODHAD]** = predpoklad, ktorý som si domyslel a treba ho potvrdiť.
> Značka **[OVERIŤ]** = fakt o externom nástroji, ktorý sa môže meniť a treba ho overiť pri implementácii.

## 1. Východiská a predpoklady

| # | Predpoklad | Stav |
|---|---|---|
| P1 | Server beží na `mac.local`, drží databázu a plánovač. Klienti (web, desktop, Android) sú len UI + voliteľne „worker“ s lokálnym modelom. | [ODHAD] |
| P2 | Backend v Pythone (repo má Python `.gitignore`), napr. FastAPI + SQLAlchemy. | [ODHAD] |
| P3 | Databáza: SQLite na začiatok (jeden server, malá záťaž), schéma kompatibilná s PostgreSQL. | [ODHAD] |
| P4 | „Predplatné“ znamená používať CLI nástroje prihlásené cez predplatné (Claude Code, Codex CLI, Gemini CLI), nie platené API kľúče. Groq a lokálne modely idú cez HTTP API. | [ODHAD] |
| P5 | Jeden používateľ (Pavel), bez viacnásobných tenantov. Autentifikácia klientov v LAN tokenom. | [ODHAD] |
| P6 | Rozklad úlohy na etapy a tásky robí sám agent („planner“), človek ho môže schváliť alebo upraviť. | [ODHAD] |

## 2. Prehľad entít

```
Task (úloha od človeka)
 └── Stage (etapa, poradie 1..n, voliteľne paralelné)
      └── Subtask (konkrétna práca pre jedného agenta, DAG závislostí)
           └── Run (jeden pokus o vykonanie; retry = nový Run)
                ├── RunEvent (stream udalostí: text, tool call, chyba…)
                └── Artifact (výstup: text, súbor, diff, odkaz)

Agent (rola + model + nástroje)  ──používa──>  ModelProfile ──patrí──> Provider
Provider ──beží na──> Node (stroj v LAN: mac.local, win11-pc, linux-box…)
Queue (logický front podľa schopností)  <──zaradený── Subtask
```

Prečo štyri úrovne a nie tri: **Run** oddeľuje „čo sa má urobiť“ (Subtask) od „ako to dopadlo pri konkrétnom pokuse“. Vďaka tomu vieme opakovať, prepnúť na iný model a porovnávať náklady bez straty histórie.

## 3. Entity podrobne

Spoločné polia všetkých tabuliek: `id` (ULID, text), `created_at`, `updated_at`.

### 3.1 Task – úloha

| Pole | Typ | Popis |
|---|---|---|
| `title` | text | Krátky názov |
| `prompt` | text | Pôvodné zadanie od človeka |
| `status` | enum TaskStatus | viď kap. 4 |
| `priority` | int 0–9 | 0 = najvyššia; dedia ju podúlohy |
| `planner_agent_id` | FK Agent | kto úlohu rozložil |
| `plan_approval` | enum `auto` / `manual` | či plán musí schváliť človek [ODHAD: predvolene `manual`] |
| `budget` | json | limity: `max_usd`, `max_tokens`, `deadline` |
| `workspace` | json | kde sa pracuje: git repo, priečinok, vetva |
| `created_by` | text | klient / používateľ |
| `result_summary` | text | záverečné zhrnutie |

### 3.2 Stage – etapa

| Pole | Typ | Popis |
|---|---|---|
| `task_id` | FK Task | |
| `seq` | int | poradie; etapa N+1 začne až po dokončení N |
| `title`, `goal` | text | čo má etapa dosiahnuť |
| `status` | enum StageStatus | |
| `exit_criteria` | text | ako spoznáme, že je hotová (môže kontrolovať „reviewer“ agent) |

Etapy sú **sekvenčné**, paralelizmus je až na úrovni Subtaskov v rámci etapy. Je to jednoduchšie na pochopenie aj v UI. [ODHAD]

### 3.3 Subtask – tásk

| Pole | Typ | Popis |
|---|---|---|
| `stage_id` | FK Stage | |
| `title`, `instructions` | text | presné zadanie pre agenta |
| `status` | enum SubtaskStatus | |
| `required_capabilities` | text[] | napr. `code`, `long_context`, `vision`, `fast`, `local_only` |
| `assigned_agent_id` | FK Agent, null | pevné pridelenie; null = rozhodne plánovač |
| `queue` | text | názov frontu (kap. 5) |
| `depends_on` | Subtask id[] | DAG v rámci etapy (tabuľka `subtask_deps`) |
| `input_artifact_ids` | Artifact id[] | výstupy iných táskov ako vstup |
| `max_attempts` | int | predvolene 3 |
| `attempt_count` | int | |
| `timeout_s` | int | |
| `requires_review` | bool | výstup musí schváliť človek alebo reviewer agent |

### 3.4 Run – pokus

| Pole | Typ | Popis |
|---|---|---|
| `subtask_id` | FK Subtask | |
| `attempt` | int | 1, 2, 3… |
| `agent_id`, `model_profile_id`, `node_id` | FK | kto, akým modelom a kde to reálne vykonal |
| `status` | enum RunStatus | `starting`, `running`, `succeeded`, `failed`, `cancelled`, `timed_out` |
| `lease_until` | timestamp | worker musí lease predlžovať (heartbeat) |
| `provider_session_id` | text | ID session v CLI/API na pokračovanie konverzácie |
| `usage` | json | `input_tokens`, `output_tokens`, `cost_usd`, `duration_ms` |
| `error` | json | `kind` (viď 6.4), `message`, `retryable` |

### 3.5 RunEvent a Artifact

- **RunEvent**: `run_id`, `seq`, `type` (`text_delta`, `tool_call`, `tool_result`, `status`, `log`, `error`), `payload` json. Ukladá sa append-only, posiela sa klientom cez WebSocket/SSE.
- **Artifact**: `run_id`, `kind` (`text`, `file`, `diff`, `url`, `json`), `name`, `content` alebo `path`/`sha256`. Súbory na disku servera, v DB len metadáta.

### 3.6 Agent – rola

Agent nie je model. Je to **rola** s promptom a nástrojmi, ktorá sa vie spustiť na viacerých modeloch.

| Pole | Typ | Popis |
|---|---|---|
| `name` | text | napr. `planner`, `coder`, `reviewer`, `researcher`, `summarizer` |
| `system_prompt` | text | |
| `tools` | text[] | povolené nástroje (shell, súbory, web, git…) |
| `capabilities` | text[] | čo agent vie (párujú sa s `required_capabilities`) |
| `model_preferences` | ModelProfile id[] | zoradené: primárny, záložné |
| `max_concurrency` | int | koľko súčasných Runov |
| `enabled` | bool | |

### 3.7 Provider, ModelProfile, Node

**Provider** – inštancia adaptéra:

| Pole | Popis |
|---|---|
| `kind` | `claude_code`, `codex_cli`, `gemini_cli`, `groq_api`, `ollama`, `lmstudio`, `openai_compat` |
| `node_id` | kde beží (CLI musí bežať na stroji, kde je prihlásené) |
| `config` | json: URL, cesta k binárke, pracovný priečinok |
| `secret_ref` | odkaz na kľúč v keychaine / `.env`, **nikdy kľúč priamo v DB** |
| `limits` | json: `max_concurrency`, `rpm`, `tpm`, `daily_quota` |
| `health` | `ok` / `degraded` / `down` / `rate_limited`, `health_checked_at` |

**ModelProfile** – konkrétny model u providera: `provider_id`, `model_name` (napr. `claude-opus-5-5`, `llama3.3:70b`), `capabilities`, `context_window`, `cost_per_mtok_in/out` (pri predplatnom 0, sleduje sa kvóta), `quality_tier` (1–3), `speed_tier`.

**Node** – stroj v LAN: `hostname`, `os` (`macos`/`windows`/`linux`/`android`), `role` (`server`, `worker`, `client`), `gpu` json, `last_seen_at`, `agent_version`. Lokálne modely na Node spravuje orchestrátor (stiahnuť, zmazať, načítať do pamäte) cez adaptér.

## 4. Stavy

### 4.1 Task

```
draft ──> planning ──> awaiting_approval ──> running ──> completed
              │              │                  │  ↑
              │              └──> draft         │  └── paused
              ▼                (úprava plánu)   ├──> failed
            failed                              └──> cancelled
```

| Stav | Význam |
|---|---|
| `draft` | vytvorená, ešte sa nerozkladá |
| `planning` | planner agent tvorí etapy a tásky |
| `awaiting_approval` | plán čaká na človeka (pri `plan_approval=manual`) |
| `running` | aspoň jedna etapa beží |
| `paused` | človek pozastavil; bežiace Runy dobehnú, nové sa nespúšťajú |
| `completed` | všetky etapy `completed` |
| `failed` | etapa zlyhala a nedá sa pokračovať |
| `cancelled` | zrušené človekom |

### 4.2 Stage

`pending → running → completed`, ďalej `failed`, `skipped`, `cancelled`.
Etapa je `completed`, keď sú všetky jej tásky `succeeded` alebo `skipped` a splnené `exit_criteria`.

### 4.3 Subtask

```
pending ──> blocked ──> ready ──> queued ──> running ──> succeeded
                ↑                    ↑          │
                │                    │          ├──> needs_review ──> succeeded
                │                    └─ retry ──┤                └──> ready (vrátiť)
                │                               ├──> failed (vyčerpané pokusy)
                └───────────────────────────────┴──> cancelled / skipped
```

| Stav | Význam |
|---|---|
| `pending` | vytvorený, etapa ešte nezačala |
| `blocked` | čaká na závislosti (`depends_on`) |
| `ready` | závislosti splnené, môže ísť do frontu |
| `queued` | vo fronte, čaká na voľného agenta/providera |
| `running` | existuje aktívny Run s platným lease |
| `needs_review` | hotový, čaká na schválenie (`requires_review`) |
| `succeeded` | hotový |
| `failed` | zlyhal po `max_attempts` |
| `skipped` / `cancelled` | preskočený / zrušený |

Pravidlá:
- Prechody robí len plánovač na serveri, v transakcii, a každý prechod zapíše `RunEvent`/audit záznam.
- Retry: pri `error.retryable=true` a `attempt_count < max_attempts` ide tásk späť do `queued`, s exponenciálnym odkladom. Pri `rate_limited` sa skúsi **iný ModelProfile** z `model_preferences`.
- Zlyhaný tásk zastaví etapu, ak ho nikto neoznačí ako `skipped`. [ODHAD]

## 5. Fronty a plánovanie

**Jedna tabuľka `queue_items`** v DB (nie Redis), lebo ide o jeden server a desiatky až stovky táskov. [ODHAD]

| Pole | Popis |
|---|---|
| `subtask_id` | |
| `queue` | názov frontu |
| `priority` | z Tasku, môže sa upraviť |
| `available_at` | kvôli odkladu pri retry |
| `leased_by`, `lease_until` | worker, ktorý si položku vzal |

**Fronty podľa typu práce** (navrhované):

| Front | Typické tásky | Predvolené modely |
|---|---|---|
| `planning` | rozklad úlohy, review plánu | Claude (najvyššia kvalita) |
| `code` | písanie a úprava kódu | Claude Code, Codex |
| `research` | čítanie, sumarizácia dlhých textov | Gemini (dlhý kontext) |
| `fast` | klasifikácia, krátke odpovede, routing | Groq, malý lokálny model |
| `local` | citlivé dáta, ktoré nesmú opustiť LAN | len Ollama / LM Studio |

**Výber vykonávateľa** (plánovač, cyklus každých pár sekúnd):
1. Vezme `ready` tásky, zaradí ich do frontu (`queued`).
2. Pre položku s najvyššou prioritou a najstarším `available_at` nájde Agenta, ktorého `capabilities` pokrývajú `required_capabilities`.
3. Prejde `model_preferences` agenta a vyberie prvý ModelProfile, ktorého Provider je `health=ok`, má voľnú kapacitu (`max_concurrency`, `rpm`) a zostáva mu kvóta/rozpočet.
4. Vytvorí Run, nastaví lease a odovzdá prácu adaptéru (na serveri alebo na vzdialenom Node cez worker).
5. Ak nikto nie je voľný, položka zostáva vo fronte.

Kapacitné limity sú **na Provideri**, nie na fronte, lebo predplatné Claude/Codex má spoločný limit pre všetky typy práce.

## 6. Jednotné rozhranie adaptérov

### 6.1 Typy providerov

| Kind | Spôsob volania | Poznámka |
|---|---|---|
| `claude_code` | CLI `claude -p … --output-format stream-json`, alebo Claude Agent SDK | predplatné Pro/Max; beží na Node, kde je prihlásený [OVERIŤ] |
| `codex_cli` | CLI `codex exec --json …` | predplatné ChatGPT [OVERIŤ] |
| `gemini_cli` | CLI `gemini -p … --output-format json` | prihlásenie Google účtom [OVERIŤ] |
| `groq_api` | HTTP, OpenAI-kompatibilné `/openai/v1/chat/completions` | API kľúč |
| `ollama` | HTTP `/api/chat`, správa modelov `/api/pull`, `/api/tags`, `/api/delete`, `/api/ps` | lokálny, spravovateľný |
| `lmstudio` | HTTP OpenAI-kompatibilné `/v1/...` (port 1234), správa cez `lms` CLI | lokálny [OVERIŤ správu modelov] |

Dve rodiny: **agentické CLI** (samy spúšťajú nástroje, editujú súbory, majú session) a **chat API** (len text; nástroje musí vykonať orchestrátor). Rozhranie pokrýva obe, rozdiel hlási cez `capabilities`.

Pozor: podmienky predplatného (najmä Claude a ChatGPT) môžu obmedzovať automatizované alebo viacnásobné súbežné používanie. Treba ich skontrolovať pred nasadením. [OVERIŤ]

### 6.2 Rozhranie (Python, návrh)

```python
from typing import AsyncIterator, Literal, Protocol
from pydantic import BaseModel

class ProviderCapabilities(BaseModel):
    agentic: bool             # vie sám spúšťať nástroje a meniť súbory
    streaming: bool
    tools: bool               # function calling cez API
    vision: bool
    sessions: bool            # vie pokračovať v predchádzajúcej konverzácii
    manages_models: bool      # vie sťahovať/mazať modely (Ollama, LM Studio)
    max_context: int | None

class RunRequest(BaseModel):
    run_id: str
    model: str
    system_prompt: str
    messages: list[dict]      # {"role": "user"|"assistant", "content": ...}
    tools: list[str] = []     # povolené nástroje (pre agentické CLI)
    workspace: str | None = None   # pracovný priečinok
    session_id: str | None = None  # pokračovanie
    timeout_s: int = 600
    max_output_tokens: int | None = None

class RunEvent(BaseModel):
    type: Literal["text_delta", "tool_call", "tool_result",
                  "status", "log", "usage", "error", "done"]
    payload: dict

class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0     # 0 pri predplatnom a lokálnych
    duration_ms: int = 0

class RunResult(BaseModel):
    status: Literal["succeeded", "failed", "cancelled", "timed_out"]
    output_text: str
    artifacts: list[dict] = []
    session_id: str | None = None
    usage: Usage
    error: "ProviderError | None" = None

class HealthStatus(BaseModel):
    state: Literal["ok", "degraded", "down", "rate_limited"]
    detail: str = ""
    retry_after_s: int | None = None

class ModelInfo(BaseModel):
    name: str
    size_bytes: int | None = None
    loaded: bool = False
    context_window: int | None = None


class ProviderAdapter(Protocol):
    kind: str
    capabilities: ProviderCapabilities

    async def health(self) -> HealthStatus: ...
    async def list_models(self) -> list[ModelInfo]: ...

    def run(self, req: RunRequest) -> AsyncIterator[RunEvent]:
        """Streamuje udalosti; posledná je `done` s RunResult v payload."""
        ...

    async def cancel(self, run_id: str) -> None: ...


class ModelManager(Protocol):
    """Len pre lokálnych providerov (manages_models=True)."""
    async def pull(self, model: str) -> AsyncIterator[RunEvent]: ...  # priebeh
    async def delete(self, model: str) -> None: ...
    async def load(self, model: str) -> None: ...
    async def unload(self, model: str) -> None: ...
```

### 6.3 Ako sa adaptéry líšia vnútri

- **CLI adaptéry** spúšťajú proces (`asyncio.create_subprocess_exec`), čítajú JSON riadky zo stdout a prekladajú ich na `RunEvent`. `cancel` = SIGTERM, potom SIGKILL. `workspace` = `cwd` procesu.
- **HTTP adaptéry** (Groq, Ollama, LM Studio) zdieľajú jeden `OpenAICompatAdapter` s rôznym `base_url`; Ollama má navyše `ModelManager` cez natívne `/api/*`.
- **Vzdialený Node**: na stroji v LAN beží malý worker, ktorý hostí adaptéry lokálne a so serverom komunikuje cez WebSocket (server posiela `RunRequest`, worker streamuje `RunEvent`). Server tak nepotrebuje vedieť, či model beží u neho alebo inde. [ODHAD]

### 6.4 Normalizované chyby

```python
class ProviderError(BaseModel):
    kind: Literal["rate_limited", "quota_exhausted", "auth", "timeout",
                  "context_too_long", "invalid_request", "provider_down",
                  "cancelled", "unknown"]
    message: str
    retryable: bool
    retry_after_s: int | None = None
```

Plánovač reaguje podľa `kind`: `rate_limited`/`quota_exhausted` → iný model a Provider dočasne `rate_limited`; `auth` → Provider `down` a upozornenie človeku; `context_too_long` → model s väčším kontextom; `timeout`/`provider_down` → retry.

## 7. Otvorené otázky pre Pavla

1. **Technológia**: súhlasíš s Pythonom (FastAPI) na serveri a SQLite na začiatok? A čím desktop/Android klient: Tauri, Electron, alebo len PWA vo WebView?
2. **Schvaľovanie plánu**: má človek vždy schváliť rozklad úlohy, alebo len pri väčších úlohách (napr. nad určitý rozpočet)?
3. **Kde bežia CLI**: Claude Code, Codex a Gemini CLI budú prihlásené len na `mac.local`, alebo aj na iných strojoch v LAN?
4. **Lokálne modely**: ktoré stroje majú GPU a čo na nich beží teraz (Ollama, LM Studio, iné)?
5. **Pracovný priestor**: pracujú agenti hlavne nad git repozitármi (každý tásk vo vlastnej vetve/worktree), alebo aj nad bežnými súbormi a dokumentmi?
6. **Citlivé dáta**: existujú úlohy, ktoré nesmú ísť do cloudu (front `local`)?
7. **Android**: má byť Android len ovládací klient, alebo aj vykonávať prácu?
