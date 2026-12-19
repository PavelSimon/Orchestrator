"""Engine: naplánuje úlohu a spúšťa etapy (sekvenčne) a tásky (paralelne).

Každý pokus o tásk je samostatný Run. Pri zlyhaní, ktoré sa dá zopakovať,
vznikne nový Run (až do max_attempts) s exponenciálnym odkladom.
Stav sa priebežne ukladá do SQLite, takže ho vidno aj po reštarte.
"""

from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from .agents import AgentError, AgentRegistry, local_hostname
from .models import (
    Run,
    RunEvent,
    RunStatus,
    Stage,
    StageStatus,
    Subtask,
    SubtaskStatus,
    Task,
    TaskStatus,
    now,
)
from .nodes import register_known_nodes
from .planner import Planner
from .schemas import Plan

log = logging.getLogger("orchestrator")

# Koľko znakov z výsledku tásku sa posiela ďalším etapám ako kontext.
CONTEXT_CHARS = 4000
INTERRUPTED = "Prerušené reštartom servera"


class Orchestrator:
    def __init__(
        self,
        planner: Planner,
        agents: AgentRegistry,
        sessions: sessionmaker,
        max_parallel: int = 4,
        retry_delay: float = 2.0,
        max_attempts: int = 3,
    ):
        self.planner = planner
        self.agents = agents
        self.sessions = sessions
        self.retry_delay = retry_delay
        self.max_parallel = max_parallel
        self.max_attempts = max_attempts
        self.node_ids: dict[str, str] = {}
        self._sem = asyncio.Semaphore(max_parallel)
        self._bg: set[asyncio.Task] = set()

    # --- životný cyklus --------------------------------------------------

    def startup(self) -> None:
        with self.sessions() as s:
            self._recover_interrupted(s)
            self.node_ids = register_known_nodes(s, self.agents)

    @staticmethod
    def _recover_interrupted(s: Session) -> None:
        """Úlohy rozbehnuté pred reštartom označí ako zlyhané (pokračovanie zatiaľ nepodporujeme)."""
        active = [TaskStatus.DRAFT, TaskStatus.PLANNING, TaskStatus.RUNNING]
        for task in s.scalars(select(Task).where(Task.status.in_(active))):
            task.status, task.error, task.finished_at = TaskStatus.FAILED, INTERRUPTED, now()
        s.execute(update(Stage).where(Stage.status == StageStatus.RUNNING).values(status=StageStatus.FAILED))
        s.execute(
            update(Subtask)
            .where(Subtask.status.in_([SubtaskStatus.QUEUED, SubtaskStatus.RUNNING]))
            .values(status=SubtaskStatus.FAILED)
        )
        s.execute(
            update(Run)
            .where(Run.status.in_([RunStatus.STARTING, RunStatus.RUNNING]))
            .values(
                status=RunStatus.FAILED,
                finished_at=now(),
                error={"kind": "cancelled", "message": INTERRUPTED, "retryable": False},
            )
        )
        s.commit()

    def reconfigure(
        self, planner: Planner, agents: AgentRegistry, max_parallel: int | None = None, max_attempts: int | None = None
    ) -> None:
        """Použije nové nastavenia. Bežiace tásky dobehnú s agentom, ktorého už majú."""
        self.planner, self.agents = planner, agents
        if max_attempts is not None:
            self.max_attempts = max_attempts
        if max_parallel is not None and max_parallel != self.max_parallel:
            self.max_parallel = max_parallel
            self._sem = asyncio.Semaphore(max_parallel)
        with self.sessions() as s:
            self.node_ids = register_known_nodes(s, agents)

    async def wait_idle(self) -> None:
        while self._bg:
            await asyncio.gather(*list(self._bg))

    # --- úlohy -----------------------------------------------------------

    def submit(self, prompt: str, priority: int = 5) -> str:
        with self.sessions() as s:
            task = Task(title=prompt[:60], prompt=prompt, priority=priority, planner=type(self.planner).__name__)
            s.add(task)
            s.commit()
            task_id = task.id
        t = asyncio.create_task(self.run(task_id))
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)
        return task_id

    async def run(self, task_id: str) -> None:
        with self.sessions() as s:
            task = s.get(Task, task_id)
            try:
                task.status = TaskStatus.PLANNING
                s.commit()
                plan = await self.planner.plan(task.prompt, self.agents.infos())
                self._apply_plan(task, plan)
                task.status = TaskStatus.RUNNING
                s.commit()

                context = ""
                for stage in task.stages:
                    await self._run_stage(s, task, stage, context)
                    if stage.status == StageStatus.FAILED:
                        raise RuntimeError(f"Etapa '{stage.title}' zlyhala.")
                    context += self._stage_context(stage)
                task.status = TaskStatus.COMPLETED
            except Exception as e:  # noqa: BLE001 – stav chceme ukázať v UI
                log.exception("Úloha %s zlyhala", task_id)
                task.status = TaskStatus.FAILED
                task.error = str(e)
            finally:
                task.finished_at = now()
                s.commit()

    # --- záznam ťahu konverzácie (conversations.py) ------------------------
    #
    # Každý ťah konverzácie je úloha v Úlohách: rozhodnutie orchestrátora je
    # "plánovanie" (planner_usage), delegované tásky bežia ako bežná etapa (Runy
    # s retry a spotrebou pre Štatistiky) a zhrnutie výsledkov je ďalšia etapa.

    def create_record_task(self, title: str, prompt: str, source: dict, planner: str, usage: dict | None) -> str:
        with self.sessions() as s:
            task = Task(
                title=title[:255], prompt=prompt, planner=planner, planner_usage=usage, source=source,
                status=TaskStatus.RUNNING,
            )  # fmt: skip
            s.add(task)
            s.commit()
            return task.id

    async def run_delegations(self, task_id: str, items: list, title: str, goal: str | None = None) -> list[dict]:
        """Spustí tásky (PlannedSubtask) paralelne ako novú etapu úlohy. Vráti ich výsledky."""
        names = set(self.agents.names())
        with self.sessions() as s:
            task = s.get(Task, task_id)
            stage = Stage(seq=len(task.stages) + 1, title=title, goal=goal)
            for j, it in enumerate(items, 1):
                agent = it.agent if it.agent in names else self.agents.default().name
                stage.subtasks.append(
                    Subtask(
                        seq=j, title=it.title[:255], instructions=it.instructions, assigned_agent=agent,
                        required_capabilities=list(getattr(it, "required_capabilities", []) or []),
                        max_attempts=self.max_attempts,
                    )
                )  # fmt: skip
            task.stages.append(stage)
            s.commit()
            await self._run_stage(s, task, stage, "")
            return [
                {
                    "subtask_id": st.id, "title": st.title, "agent": st.assigned_agent, "status": getattr(st.status, "value", st.status),
                    "result": st.result, "attempts": st.attempt_count,
                    "error": (st.runs[-1].error or {}).get("message") if st.runs and st.runs[-1].error else None,
                }
                for st in stage.subtasks
            ]  # fmt: skip

    def add_record_step(
        self, task_id: str, title: str, agent: str, model: str | None, instructions: str,
        output: str | None, usage: dict | None, error: str | None = None,
    ) -> None:  # fmt: skip
        """Zapíše hotový krok (napr. zhrnutie orchestrátorom) ako etapu s jedným pokusom."""
        ok = error is None
        with self.sessions() as s:
            task = s.get(Task, task_id)
            stage = Stage(seq=len(task.stages) + 1, title=title, status=StageStatus.COMPLETED if ok else StageStatus.FAILED)
            sub = Subtask(
                seq=1, title=title, instructions=instructions, assigned_agent=agent, max_attempts=1, attempt_count=1,
                status=SubtaskStatus.SUCCEEDED if ok else SubtaskStatus.FAILED, result=output,
            )  # fmt: skip
            sub.runs.append(
                Run(
                    attempt=1, agent=agent, model=model, node_id=self.node_ids.get(local_hostname()),
                    status=RunStatus.SUCCEEDED if ok else RunStatus.FAILED, output_text=output, usage=usage,
                    error=None if ok else {"kind": "provider_error", "message": error, "retryable": False},
                    started_at=now(), finished_at=now(),
                )
            )  # fmt: skip
            stage.subtasks.append(sub)
            task.stages.append(stage)
            s.commit()

    def finish_record_task(self, task_id: str, ok: bool, summary: str | None = None, error: str | None = None) -> None:
        with self.sessions() as s:
            task = s.get(Task, task_id)
            if task is None:
                return
            task.status = TaskStatus.COMPLETED if ok else TaskStatus.FAILED
            task.result_summary = summary or task.result_summary
            task.error = error
            task.finished_at = now()
            s.commit()

    def _apply_plan(self, task: Task, plan: Plan) -> None:
        names = set(self.agents.names())
        task.title = plan.title[:255] or task.title
        task.result_summary = plan.summary
        task.planner_usage = plan._usage
        for i, ps in enumerate(plan.stages, 1):
            stage = Stage(seq=i, title=ps.title, goal=ps.goal)
            for j, pt in enumerate(ps.subtasks, 1):
                # Ak plánovač priradil neexistujúceho agenta, použije sa predvolený.
                agent = pt.agent if pt.agent in names else self.agents.default().name
                stage.subtasks.append(
                    Subtask(
                        seq=j,
                        title=pt.title,
                        instructions=pt.instructions,
                        assigned_agent=agent,
                        required_capabilities=pt.required_capabilities,
                        max_attempts=self.max_attempts,
                    )
                )
            task.stages.append(stage)

    async def _run_stage(self, s: Session, task: Task, stage: Stage, context: str) -> None:
        stage.status = StageStatus.RUNNING
        for st in stage.subtasks:
            st.status = SubtaskStatus.QUEUED
        s.commit()
        await asyncio.gather(*(self._run_subtask(s, task, st, context) for st in stage.subtasks))
        ok = all(st.status == SubtaskStatus.SUCCEEDED for st in stage.subtasks)
        stage.status = StageStatus.COMPLETED if ok else StageStatus.FAILED
        s.commit()

    async def _run_subtask(self, s: Session, task: Task, st: Subtask, context: str) -> None:
        agent = self.agents.get(st.assigned_agent or "") or self.agents.default()
        while True:
            async with self._sem:
                st.status = SubtaskStatus.RUNNING
                st.attempt_count += 1
                run = Run(
                    attempt=st.attempt_count,
                    agent=agent.name,
                    model=agent.model,
                    node_id=self.node_ids.get(agent.info().node),
                    status=RunStatus.RUNNING,
                    started_at=now(),
                )
                st.runs.append(run)
                s.commit()
                self._event(s, run, "status", {"status": "running"})
                try:
                    out = await agent.run(st, task.prompt, context)
                    run.status, run.output_text, run.usage = RunStatus.SUCCEEDED, out.text, out.usage
                    st.status, st.result = SubtaskStatus.SUCCEEDED, out.text
                    err = None
                except AgentError as e:
                    err = {"kind": e.kind, "message": str(e), "retryable": e.retryable}
                except Exception as e:  # noqa: BLE001
                    # GUESS: neznáma chyba sa skúsi zopakovať.
                    err = {"kind": "unknown", "message": str(e) or type(e).__name__, "retryable": True}
                run.finished_at = now()
                if err:
                    log.warning("Run %s (%s) zlyhal: %s", run.id, st.title, err["message"])
                    run.status, run.error = RunStatus.FAILED, err
                    self._event(s, run, "error", err)
                else:
                    self._event(s, run, "status", {"status": "succeeded"})
                s.commit()
            if not err:
                return
            if not err["retryable"] or st.attempt_count >= st.max_attempts:
                st.status = SubtaskStatus.FAILED
                s.commit()
                return
            st.status = SubtaskStatus.QUEUED
            s.commit()
            await asyncio.sleep(self.retry_delay * 2 ** (st.attempt_count - 1))

    @staticmethod
    def _event(s: Session, run: Run, type_: str, payload: dict) -> None:
        s.add(RunEvent(run_id=run.id, type=type_, payload=payload))

    @staticmethod
    def _stage_context(stage: Stage) -> str:
        lines = [f"## {stage.title}"]
        for st in stage.subtasks:
            lines.append(f"### {st.title} ({st.assigned_agent})\n{(st.result or '')[:CONTEXT_CHARS]}")
        return "\n".join(lines) + "\n\n"
