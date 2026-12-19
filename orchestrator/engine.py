"""Engine: naplánuje úlohu a spúšťa etapy (sekvenčne) a tásky (paralelne)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from .agents import AgentRegistry
from .models import Stage, Status, Subtask, Task
from .planner import Planner

log = logging.getLogger("orchestrator")

# Koľko znakov z výsledku tásku sa posiela ďalším etapám ako kontext.
CONTEXT_CHARS = 4000


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Orchestrator:
    def __init__(self, planner: Planner, agents: AgentRegistry, max_parallel: int = 4):
        self.planner = planner
        self.agents = agents
        self.tasks: dict[str, Task] = {}
        self._sem = asyncio.Semaphore(max_parallel)
        self._bg: set[asyncio.Task] = set()

    def submit(self, prompt: str) -> Task:
        task = Task(prompt=prompt)
        self.tasks[task.id] = task
        t = asyncio.create_task(self.run(task))
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return task

    async def run(self, task: Task) -> Task:
        try:
            task.status = Status.PLANNING
            plan = await self.planner.plan(task.prompt, self.agents.infos())
            task.apply_plan(plan)
            self._fix_assignments(task)

            task.status = Status.RUNNING
            context = ""
            for stage in task.stages:
                await self._run_stage(task, stage, context)
                if stage.status == Status.FAILED:
                    raise RuntimeError(f"Etapa '{stage.title}' zlyhala.")
                context += self._stage_context(stage)
            task.status = Status.DONE
        except Exception as e:  # noqa: BLE001 – stav chceme ukázať v UI
            log.exception("Úloha %s zlyhala", task.id)
            task.status = Status.FAILED
            task.error = str(e)
        finally:
            task.finished_at = _now()
        return task

    def _fix_assignments(self, task: Task) -> None:
        """Ak plánovač priradil neexistujúceho agenta, použije predvoleného."""
        names = set(self.agents.names())
        for stage in task.stages:
            for st in stage.subtasks:
                if st.agent not in names:
                    st.agent = self.agents.default().name

    async def _run_stage(self, task: Task, stage: Stage, context: str) -> None:
        stage.status = Status.RUNNING
        await asyncio.gather(*(self._run_subtask(task, st, context) for st in stage.subtasks))
        ok = all(st.status == Status.DONE for st in stage.subtasks)
        stage.status = Status.DONE if ok else Status.FAILED

    async def _run_subtask(self, task: Task, st: Subtask, context: str) -> None:
        agent = self.agents.get(st.agent) or self.agents.default()
        async with self._sem:
            st.status = Status.RUNNING
            st.started_at = _now()
            try:
                st.result = await agent.run(st, task.prompt, context)
                st.status = Status.DONE
            except Exception as e:  # noqa: BLE001
                log.exception("Task %s zlyhal", st.id)
                st.error = str(e)
                st.status = Status.FAILED
            finally:
                st.finished_at = _now()

    @staticmethod
    def _stage_context(stage: Stage) -> str:
        lines = [f"## {stage.title}"]
        for st in stage.subtasks:
            lines.append(f"### {st.title} ({st.agent})\n{(st.result or '')[:CONTEXT_CHARS]}")
        return "\n".join(lines) + "\n\n"
