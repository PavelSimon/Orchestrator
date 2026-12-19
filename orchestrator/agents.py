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
from abc import ABC, abstractmethod
from dataclasses import dataclass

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
    parts.append(f"Tvoj task: {subtask.title}\n{subtask.description}")
    return "\n\n".join(parts)


@dataclass
class AgentInfo:
    name: str
    kind: str
    description: str


class Agent(ABC):
    name: str
    kind: str
    description: str

    def info(self) -> AgentInfo:
        return AgentInfo(self.name, self.kind, self.description)

    @abstractmethod
    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> str: ...


class ClaudeAgent(Agent):
    kind = "claude"

    def __init__(self, name: str = "claude", model: str = CLAUDE_MODEL):
        from anthropic import AsyncAnthropic

        self.name = name
        self.model = model
        self.description = f"Claude ({model}) – všeobecné uvažovanie, kód, texty"
        self._client = AsyncAnthropic()

    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> str:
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
            raise RuntimeError("Claude odmietol task (refusal).")
        return "".join(b.text for b in msg.content if b.type == "text").strip()


class OllamaAgent(Agent):
    """Lokálny model v LAN cez Ollama (/api/chat)."""

    kind = "ollama"

    def __init__(self, name: str, model: str, base_url: str):
        self.name = name
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.description = f"Lokálny model {model} na {self.base_url} – lacné, súkromné úlohy"

    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> str:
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
            return r.json()["message"]["content"].strip()


class MockAgent(Agent):
    kind = "mock"

    def __init__(self, name: str = "mock", delay: float = 0.5):
        self.name = name
        self.delay = delay
        self.description = "Testovací agent bez AI – len potvrdí task"

    async def run(self, subtask: Subtask, task_prompt: str, context: str) -> str:
        await asyncio.sleep(self.delay)
        return f"[{self.name}] hotovo: {subtask.title}"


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
