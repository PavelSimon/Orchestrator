import asyncio

from fastapi.testclient import TestClient

from orchestrator.agents import Agent, AgentRegistry, MockAgent
from orchestrator.app import create_app
from orchestrator.engine import Orchestrator
from orchestrator.models import Plan, PlannedStage, PlannedSubtask, Status
from orchestrator.planner import Planner, StaticPlanner


class FailingAgent(Agent):
    name, kind, description = "bad", "mock", "vždy zlyhá"

    async def run(self, subtask, task_prompt, context):
        raise RuntimeError("boom")


class ContextAgent(MockAgent):
    """Zapamätá si kontext, ktorý dostal."""

    def __init__(self):
        super().__init__("ctx", delay=0)
        self.seen: list[str] = []

    async def run(self, subtask, task_prompt, context):
        self.seen.append(context)
        return f"out:{subtask.title}"


class FixedPlanner(Planner):
    def __init__(self, plan: Plan):
        self._plan = plan

    async def plan(self, prompt, agents):
        return self._plan


async def test_static_plan_runs_to_done():
    reg = AgentRegistry([MockAgent("a", 0), MockAgent("b", 0)])
    orch = Orchestrator(StaticPlanner(), reg)
    task = orch.submit("Napíš hello world")
    await asyncio.gather(*orch._bg)
    assert task.status == Status.DONE
    assert len(task.stages) == 3
    agents_used = {st.agent for s in task.stages for st in s.subtasks}
    assert agents_used == {"a", "b"}
    assert all(st.result for s in task.stages for st in s.subtasks)


async def test_context_flows_between_stages_and_unknown_agent_falls_back():
    agent = ContextAgent()
    plan = Plan(
        summary="s",
        stages=[
            PlannedStage(title="E1", subtasks=[PlannedSubtask(title="T1", description="d", agent="ctx")]),
            PlannedStage(title="E2", subtasks=[PlannedSubtask(title="T2", description="d", agent="neexistuje")]),
        ],
    )
    orch = Orchestrator(FixedPlanner(plan), AgentRegistry([agent]))
    task = orch.submit("x")
    await asyncio.gather(*orch._bg)
    assert task.status == Status.DONE
    assert task.stages[1].subtasks[0].agent == "ctx"
    assert agent.seen[0] == ""
    assert "out:T1" in agent.seen[1]


async def test_failed_subtask_fails_task_and_stops():
    plan = Plan(
        summary="s",
        stages=[
            PlannedStage(title="E1", subtasks=[PlannedSubtask(title="T1", description="d", agent="bad")]),
            PlannedStage(title="E2", subtasks=[PlannedSubtask(title="T2", description="d", agent="ok")]),
        ],
    )
    orch = Orchestrator(FixedPlanner(plan), AgentRegistry([FailingAgent(), MockAgent("ok", 0)]))
    task = orch.submit("x")
    await asyncio.gather(*orch._bg)
    assert task.status == Status.FAILED
    assert task.stages[0].subtasks[0].error == "boom"
    assert task.stages[1].status == Status.PENDING


def test_http_api_and_page():
    app = create_app(planner=StaticPlanner(), agents=AgentRegistry([MockAgent("m", 0)]))
    with TestClient(app) as c:
        assert "Orchestrátor" in c.get("/").text
        assert c.get("/api/info").json()["planner"] == "StaticPlanner"
        r = c.post("/api/tasks", json={"prompt": "test"})
        assert r.status_code == 201
        tid = r.json()["id"]
        for _ in range(50):
            t = c.get(f"/api/tasks/{tid}").json()
            if t["status"] in ("done", "failed"):
                break
            import time

            time.sleep(0.05)
        assert t["status"] == "done"
        assert c.get("/api/tasks/nope").status_code == 404
        assert c.post("/api/tasks", json={"prompt": ""}).status_code == 422
