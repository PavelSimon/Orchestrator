"""Plánovač: rozdelí úlohu na etapy a tásky a priradí ich agentom."""

from __future__ import annotations

from abc import ABC, abstractmethod

import json

from .agents import CLAUDE_MODEL, AgentInfo, api_usage
from .claude_cli import run_claude_cli, usage_of
from .schemas import Plan, PlannedStage, PlannedSubtask

PLANNER_SYSTEM = """Si plánovač v orchestrátore AI agentov.
Dostaneš úlohu a zoznam dostupných agentov. Rozdeľ úlohu na etapy (stages),
ktoré idú za sebou, a každú etapu na tásky (subtasks), ktoré môžu bežať
paralelne. Každý task priraď presne jednému agentovi zo zoznamu – vyber toho,
ktorý sa naň najlepšie hodí (lokálne modely na jednoduché alebo súkromné veci,
silnejšie modely na náročné uvažovanie). Použi len názvy agentov zo zoznamu.
Ku každému tásku uveď požadované schopnosti (required_capabilities), napr.
code, long_context, fast, local_only (citlivé dáta, ktoré nesmú opustiť LAN).
Drž plán malý: zvyčajne 2 až 4 etapy, 1 až 4 tásky na etapu.
Názvy a popisy píš v jazyku zadania."""


def _agents_block(agents: list[AgentInfo]) -> str:
    return "\n".join(
        f"- {a.name}: {a.description} (uzol {a.node}; schopnosti: {', '.join(a.capabilities) or '-'})" for a in agents
    )


class Planner(ABC):
    @abstractmethod
    async def plan(self, prompt: str, agents: list[AgentInfo]) -> Plan: ...


class ClaudePlanner(Planner):
    def __init__(self, model: str = CLAUDE_MODEL, api_key: str | None = None):
        from anthropic import AsyncAnthropic

        self.model = model
        self._client = AsyncAnthropic(api_key=api_key) if api_key else AsyncAnthropic()

    async def plan(self, prompt: str, agents: list[AgentInfo]) -> Plan:
        resp = await self._client.beta.messages.parse(
            model=self.model,
            max_tokens=16000,
            system=PLANNER_SYSTEM,
            output_config={"effort": "high"},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_format=Plan,
            messages=[
                {
                    "role": "user",
                    "content": f"Dostupní agenti:\n{_agents_block(agents)}\n\nÚloha:\n{prompt}",
                }
            ],
        )
        if resp.stop_reason == "refusal":
            raise RuntimeError("Claude odmietol naplánovať úlohu (refusal).")
        if resp.parsed_output is None:
            raise RuntimeError(f"Plánovač nevrátil platný plán (stop_reason={resp.stop_reason}).")
        plan = resp.parsed_output
        plan._usage = api_usage(resp)
        return plan


class ClaudeCLIPlanner(Planner):
    """Plánovač cez prihlásené `claude` CLI (predplatné) so štruktúrovaným výstupom."""

    def __init__(self, model: str = CLAUDE_MODEL, timeout: float | None = None):
        self.model = model
        self.timeout = timeout

    async def plan(self, prompt: str, agents: list[AgentInfo]) -> Plan:
        data = await run_claude_cli(
            f"Dostupní agenti:\n{_agents_block(agents)}\n\nÚloha:\n{prompt}",
            system=PLANNER_SYSTEM,
            model=self.model,
            json_schema=Plan.model_json_schema(),
            timeout=self.timeout,
        )
        out = data.get("structured_output")
        if out is None:  # záloha: JSON priamo v texte odpovede
            text = str(data.get("result") or "").strip().removeprefix("```json").removesuffix("```").strip()
            try:
                out = json.loads(text)
            except json.JSONDecodeError as e:
                raise RuntimeError(f"Plánovač (claude CLI) nevrátil platný plán: {text[:300]}") from e
        plan = Plan.model_validate(out)
        plan._usage = usage_of(data)
        return plan


class StaticPlanner(Planner):
    """Offline plánovač bez AI: pevná šablóna analýza -> realizácia -> kontrola."""

    async def plan(self, prompt: str, agents: list[AgentInfo]) -> Plan:
        names = [a.name for a in agents]

        def pick(i: int) -> str:
            return names[i % len(names)]

        return Plan(
            title=prompt[:60],
            summary=f"Šablónový plán (bez AI) pre: {prompt[:80]}",
            stages=[
                PlannedStage(
                    title="Analýza",
                    goal="Pochopiť zadanie",
                    subtasks=[PlannedSubtask(title="Rozbor zadania", instructions=prompt, agent=pick(0))],
                ),
                PlannedStage(
                    title="Realizácia",
                    goal="Urobiť prácu",
                    subtasks=[
                        PlannedSubtask(title="Časť A", instructions="Prvá polovica práce", agent=pick(0)),
                        PlannedSubtask(title="Časť B", instructions="Druhá polovica práce", agent=pick(1)),
                    ],
                ),
                PlannedStage(
                    title="Kontrola",
                    goal="Overiť výsledky",
                    subtasks=[PlannedSubtask(title="Revízia výsledkov", instructions="Skontroluj výstupy", agent=pick(0))],
                ),
            ],
        )
