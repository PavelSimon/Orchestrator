"""Agenti, ktorým orchestrátor prideľuje tásky.

V MVP sú tri druhy:
- ClaudeAgent  – volá Claude API (vyžaduje ANTHROPIC_API_KEY alebo `ant auth login`)
- OllamaAgent  – lokálny model v LAN cez Ollama HTTP API
- MockAgent    – offline agent na testovanie bez kľúčov

Codex, Groq a Gemini zatiaľ nie sú implementované (TODO).
"""

from __future__ import annotations

import asyncio
import os
import socket
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .models import Subtask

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

    def __init__(self, name: str = "claude", model: str = CLAUDE_MODEL):
        from anthropic import AsyncAnthropic

        self.name = name
        self.model = model
        self.description = f"Claude ({model}) – všeobecné uvažovanie, kód, texty"
        self.capabilities = ["code", "long_context", "reasoning"]
        self._client = AsyncAnthropic()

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
        usage = {"input_tokens": msg.usage.input_tokens, "output_tokens": msg.usage.output_tokens}
        return AgentOutput(text, usage)


class OllamaAgent(Agent):
    """Lokálny model v LAN cez Ollama (/api/chat)."""

    kind = "ollama"

    def __init__(self, name: str, model: str, base_url: str):
        self.name = name
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.node = urlparse(self.base_url).hostname or local_hostname()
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
        return AgentOutput(f"[{self.name}] hotovo: {subtask.title}")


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


def has_claude_credentials() -> bool:
    # GUESS: stačí kľúč v prostredí; profil z `ant auth login` tu nedetegujeme,
    # preto sa dá Claude vynútiť cez ORCH_USE_CLAUDE=1.
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")) or (
        os.getenv("ORCH_USE_CLAUDE") == "1"
    )


def registry_from_env() -> AgentRegistry:
    """Zostaví agentov podľa premenných prostredia.

    ORCH_OLLAMA_URL    napr. http://mac.local:11434
    ORCH_OLLAMA_MODELS čiarkou oddelený zoznam, napr. llama3.2,qwen2.5-coder
    """
    reg = AgentRegistry()
    if has_claude_credentials():
        reg.add(ClaudeAgent())
    url = os.getenv("ORCH_OLLAMA_URL")
    if url:
        for m in filter(None, (x.strip() for x in os.getenv("ORCH_OLLAMA_MODELS", "").split(","))):
            reg.add(OllamaAgent(name=f"ollama:{m}", model=m, base_url=url))
    if not reg.names():
        reg.add(MockAgent("mock-a"))
        reg.add(MockAgent("mock-b"))
    return reg
