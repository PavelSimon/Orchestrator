"""Agenti, ktorým orchestrátor prideľuje tásky.

V MVP sú štyri druhy:
- ClaudeAgent     – volá Claude API (vyžaduje ANTHROPIC_API_KEY alebo `ant auth login`)
- ClaudeCLIAgent  – volá prihlásené `claude` CLI (predplatné), viď claude_cli.py
- OllamaAgent     – lokálny model v LAN cez Ollama HTTP API
- MockAgent    – offline agent na testovanie bez kľúčov

Codex, Groq a Gemini zatiaľ nie sú implementované (TODO).
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .claude_cli import ClaudeCLIError, run_claude_cli, usage_of
from .config import env_flag, is_loopback
from .models import Subtask

log = logging.getLogger(__name__)

CLAUDE_MODEL = os.getenv("ORCH_CLAUDE_MODEL", "claude-opus-5-5")

AGENT_SYSTEM = (
    "Si agent v tíme AI agentov, ktorý riadi orchestrátor. Dostaneš jeden konkrétny "
    "task. Vyrieš ho a vráť priamo výsledok (text, kód alebo návrh), bez úvodu. "
    "Odpovedaj v jazyku zadania."
)


def build_prompt(subtask: Subtask, task_prompt: str, context: str) -> str:
    parts = [f"Celková úloha: {task_prompt}"]
    if context:
        parts.append(f"Výsledky predchádzajúcich etáp:\n{context}")
    parts.append(f"Tvoj task: {subtask.title}\n{subtask.instructions}")
    return "\n\n".join(parts)


def api_usage(msg) -> dict:
    """Spotreba z odpovede Claude API (Message)."""
    u = msg.usage
    return {
        "input_tokens": u.input_tokens,
        "output_tokens": u.output_tokens,
        "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        "cache_write_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
        "models": [msg.model],
        "via": "claude-api",
    }


def local_hostname() -> str:
    return os.getenv("ORCH_HOSTNAME") or socket.gethostname()


@dataclass
class AgentInfo:
    name: str
    kind: str
    description: str
    model: str | None
    node: str
    capabilities: list[str]


@dataclass
class AgentOutput:
    text: str
    usage: dict = field(default_factory=dict)


class AgentError(Exception):
    """Normalizovaná chyba (data-model.md 6.4)."""

    def __init__(self, kind: str, message: str, retryable: bool):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


class Agent(ABC):
    name: str
    kind: str
    description: str
    model: str | None = None
    node: str = ""  # hostname uzla, kde agent reálne beží
    capabilities: list[str] = []

    def info(self) -> AgentInfo:
        return AgentInfo(
            self.name, self.kind, self.description, self.model, self.node or local_hostname(), list(self.capabilities)
        )

    @abstractmethod
    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> AgentOutput: ...


class ClaudeAgent(Agent):
    kind = "claude"

    def __init__(self, name: str = "claude", model: str = CLAUDE_MODEL, api_key: str | None = None):
        from anthropic import AsyncAnthropic

        self.name = name
        self.model = model
        self.description = f"Claude ({model}) – všeobecné uvažovanie, kód, texty"
        self.capabilities = ["code", "long_context", "reasoning"]
        self._client = AsyncAnthropic(api_key=api_key) if api_key else AsyncAnthropic()

    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> AgentOutput:
        import anthropic

        try:
            return await self._run(subtask, task_prompt, context)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            raise AgentError("auth", str(e), retryable=False) from e
        except anthropic.BadRequestError as e:
            raise AgentError("invalid_request", str(e), retryable=False) from e
        except anthropic.RateLimitError as e:
            raise AgentError("rate_limited", str(e), retryable=True) from e
        except anthropic.APIConnectionError as e:
            raise AgentError("provider_down", str(e), retryable=True) from e

    async def _run(self, subtask: Subtask, task_prompt: str, context: str) -> AgentOutput:
        async with self._client.beta.messages.stream(
            model=self.model,
            max_tokens=64000,
            system=AGENT_SYSTEM,
            output_config={"effort": "medium"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[{"role": "user", "content": build_prompt(subtask, task_prompt, context)}],
        ) as stream:
            msg = await stream.get_final_message()
        if msg.stop_reason == "refusal":
            raise AgentError("refusal", "Claude odmietol task (refusal).", retryable=False)
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        return AgentOutput(text, api_usage(msg))


class ClaudeCLIAgent(Agent):
    """Claude cez prihlásené `claude` CLI – využíva predplatné, nie API kľúč."""

    kind = "claude-cli"

    def __init__(self, name: str = "claude", model: str = CLAUDE_MODEL, timeout: float | None = None):
        self.name = name
        self.model = model
        self.timeout = timeout
        self.description = f"Claude ({model}, cez claude CLI) – všeobecné uvažovanie, kód, texty"
        self.capabilities = ["code", "long_context", "reasoning"]

    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> AgentOutput:
        try:
            data = await run_claude_cli(
                build_prompt(subtask, task_prompt, context), system=AGENT_SYSTEM, model=self.model, timeout=self.timeout
            )
        except ClaudeCLIError as e:
            raise AgentError(e.kind, str(e), e.retryable) from e
        return AgentOutput(str(data.get("result") or "").strip(), usage_of(data))


class OllamaAgent(Agent):
    """Lokálny model v LAN cez Ollama (/api/chat)."""

    kind = "ollama"

    def __init__(self, name: str, model: str, base_url: str):
        self.name = name
        self.model = model
        self.base_url = base_url.rstrip("/")
        host = urlparse(self.base_url).hostname
        # Ollama na localhost beží na samotnom serveri – nie je to ďalší počítač v LAN.
        self.node = local_hostname() if not host or is_loopback(host) else host
        self.description = f"Lokálny model {model} na {self.node} – lacné, súkromné úlohy (dáta neopustia LAN)"
        self.capabilities = ["local_only", "fast"]

    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> AgentOutput:
        try:
            return await self._run(subtask, task_prompt, context)
        except httpx.TimeoutException as e:
            raise AgentError("timeout", str(e), retryable=True) from e
        except httpx.ConnectError as e:
            raise AgentError("provider_down", str(e), retryable=True) from e

    async def _run(self, subtask: Subtask, task_prompt: str, context: str) -> AgentOutput:
        async with httpx.AsyncClient(timeout=600) as client:
            r = await client.post(
                f"{self.base_url}/api/chat",
                json={
                    "model": self.model,
                    "stream": False,
                    "messages": [
                        {"role": "system", "content": AGENT_SYSTEM},
                        {"role": "user", "content": build_prompt(subtask, task_prompt, context)},
                    ],
                },
            )
            r.raise_for_status()
            data = r.json()
            usage = {
                "input_tokens": data.get("prompt_eval_count", 0),
                "output_tokens": data.get("eval_count", 0),
                "cost_usd": 0.0,
                "duration_ms": round(data["total_duration"] / 1e6) if data.get("total_duration") else None,
                "via": "ollama",
            }
            return AgentOutput(data["message"]["content"].strip(), usage)


class MockAgent(Agent):
    kind = "mock"

    def __init__(self, name: str = "mock", delay: float = 0.5):
        self.name = name
        self.delay = delay
        self.description = "Testovací agent bez AI – len potvrdí task"

    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> AgentOutput:
        await asyncio.sleep(self.delay)
        text = f"[{self.name}] hotovo: {subtask.title}"
        return AgentOutput(text, {"input_tokens": len(subtask.instructions or ""), "output_tokens": len(text), "duration_ms": round(self.delay * 1000), "via": "mock"})


class AgentRegistry:
    def __init__(self, agents: list[Agent] | None = None):
        self._agents: dict[str, Agent] = {}
        for a in agents or []:
            self.add(a)

    def add(self, agent: Agent) -> None:
        self._agents[agent.name] = agent

    def get(self, name: str) -> Agent | None:
        return self._agents.get(name)

    def names(self) -> list[str]:
        return list(self._agents)

    def infos(self) -> list[AgentInfo]:
        return [a.info() for a in self._agents.values()]

    def default(self) -> Agent:
        return next(iter(self._agents.values()))

    def ollama_runtimes(self) -> dict[str, dict]:
        """Lokálne modely zoskupené podľa uzla (pre register uzlov)."""
        out: dict[str, dict] = {}
        for a in self._agents.values():
            if isinstance(a, OllamaAgent):
                rt = out.setdefault(a.node, {"ollama": {"url": a.base_url, "models": []}})
                rt["ollama"]["models"].append(a.model)
        return out


def claude_backend() -> str | None:
    """Ako sa volá Claude: "cli" (predplatné), "api" (kľúč) alebo None (vypnuté).

    ORCH_CLAUDE_BACKEND = cli | api | off. Bez nastavenia: "api", ak je v prostredí
    ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN alebo ORCH_USE_CLAUDE=1, inak vypnuté.
    """
    b = (os.getenv("ORCH_CLAUDE_BACKEND") or "").strip().lower()
    if b in {"cli", "api"}:
        return b
    if b in {"off", "none", "0"}:
        return None
    if os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN") or env_flag("ORCH_USE_CLAUDE"):
        return "api"
    return None


def has_claude_credentials() -> bool:
    return claude_backend() is not None


def _is_cloud_model(name: str, meta: dict | None = None) -> bool:
    # Modely ":cloud" bežia na ollama.com – zadanie by opustilo LAN.
    return name.split(":")[-1].endswith("cloud") or bool((meta or {}).get("remote_host"))


def _is_embedding_model(name: str, meta: dict) -> bool:
    fam = ((meta.get("details") or {}).get("family") or "").lower()
    return "embed" in name.lower() or "bert" in fam


def discover_ollama_models(url: str) -> list[str]:
    """Lokálne chatovacie modely na Ollama serveri (bez cloud a embedding modelov)."""
    try:
        r = httpx.get(f"{url.rstrip('/')}/api/tags", timeout=5)
        r.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("Ollama %s nedostupná: %s", url, e)
        return []
    out = []
    for m in r.json().get("models", []):
        name = m.get("name", "")
        if name and not _is_cloud_model(name, m) and not _is_embedding_model(name, m):
            out.append(name)
    return out


def ollama_models_from_env(url: str) -> list[str]:
    raw = os.getenv("ORCH_OLLAMA_MODELS", "").strip()
    models: str | list[str] = "auto" if raw.lower() == "auto" else [x.strip() for x in raw.split(",") if x.strip()]
    return resolve_ollama_models(url, models, env_flag("ORCH_OLLAMA_ALLOW_CLOUD"))


def resolve_ollama_models(url: str, models: str | list[str], allow_cloud: bool = False) -> list[str]:
    models = discover_ollama_models(url) if models == "auto" else list(models)
    if not allow_cloud:
        dropped = [m for m in models if _is_cloud_model(m)]
        if dropped:
            log.warning("Vynechávam cloud modely %s (povoliť: ORCH_OLLAMA_ALLOW_CLOUD=1)", dropped)
        models = [m for m in models if not _is_cloud_model(m)]
    return models


def registry_from_env() -> AgentRegistry:
    """Zostaví agentov podľa premenných prostredia.

    ORCH_CLAUDE_BACKEND cli | api | off (viď claude_backend)
    ORCH_OLLAMA_URL     napr. http://localhost:11434
    ORCH_OLLAMA_MODELS  čiarkou oddelený zoznam (napr. llama3.2,qwen2.5-coder) alebo "auto"
    """
    reg = AgentRegistry()
    backend = claude_backend()
    if backend == "cli":
        reg.add(ClaudeCLIAgent())
    elif backend == "api":
        reg.add(ClaudeAgent())
    url = os.getenv("ORCH_OLLAMA_URL")
    if url:
        for m in ollama_models_from_env(url):
            reg.add(OllamaAgent(name=f"ollama:{m}", model=m, base_url=url))
    if not reg.names():
        reg.add(MockAgent("mock-a"))
        reg.add(MockAgent("mock-b"))
    return reg


def candidates_from_settings(cfg, anthropic_api_key: str | None = None) -> list[Agent]:
    """Všetci agenti podľa platných nastavení (settings.Settings), vrátane vypnutých.

    Pozor: pri Ollama hoste s models="auto" sa synchrónne pýta /api/tags.
    """
    out: list[Agent] = []
    if cfg.claude_backend == "cli":
        out.append(ClaudeCLIAgent(model=cfg.claude_model, timeout=cfg.claude_timeout))
    elif cfg.claude_backend == "api":
        out.append(ClaudeAgent(model=cfg.claude_model, api_key=anthropic_api_key))
    multi = sum(h.enabled for h in cfg.ollama_hosts) > 1
    for host in cfg.ollama_hosts:
        if not host.enabled:
            continue
        node = urlparse(host.url).hostname or "local"
        for m in resolve_ollama_models(host.url, host.models, cfg.ollama_allow_cloud):
            # Rovnaký model na viacerých hostoch odlíšime menom hosta.
            out.append(OllamaAgent(name=f"ollama:{m}@{node}" if multi else f"ollama:{m}", model=m, base_url=host.url))
    return out


def active_registry(candidates: list[Agent], disabled: list[str]) -> AgentRegistry:
    """Agenti bez vypnutých; ak nezostane žiadny, dvaja testovací."""
    reg = AgentRegistry([a for a in candidates if a.name not in set(disabled)])
    if not reg.names():
        reg.add(MockAgent("mock-a"))
        reg.add(MockAgent("mock-b"))
    return reg
