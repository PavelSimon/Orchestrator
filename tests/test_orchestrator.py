import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from orchestrator.agents import Agent, AgentError, AgentOutput, AgentRegistry, MockAgent, OllamaAgent
from orchestrator.app import create_app
from orchestrator.db import init_db, make_engine
from orchestrator.engine import INTERRUPTED, Orchestrator
from orchestrator.models import Node, Run, RunEvent, RunStatus, Stage, StageStatus, Subtask, Task, TaskStatus
from orchestrator.planner import Planner, StaticPlanner
from orchestrator.schemas import Plan, PlannedStage, PlannedSubtask


class FailingAgent(Agent):
    name, kind, description = "bad", "mock", "vždy zlyhá"

    def __init__(self, exc: Exception | None = None):
        self.exc = exc or RuntimeError("boom")
        self.calls = 0

    async def run(self, subtask, task_prompt, context):
        self.calls += 1
        raise self.exc


class FlakyAgent(MockAgent):
    """Prvý pokus zlyhá, druhý prejde."""

    def __init__(self):
        super().__init__("flaky", delay=0)
        self.calls = 0

    async def run(self, subtask, task_prompt, context):
        self.calls += 1
        if self.calls == 1:
            raise AgentError("rate_limited", "limit", retryable=True)
        return AgentOutput("ok", {"output_tokens": 3})


class ContextAgent(MockAgent):
    def __init__(self):
        super().__init__("ctx", delay=0)
        self.seen: list[str] = []

    async def run(self, subtask, task_prompt, context):
        self.seen.append(context)
        return AgentOutput(f"out:{subtask.title}")


class FixedPlanner(Planner):
    def __init__(self, plan: Plan):
        self._plan = plan

    async def plan(self, prompt, agents):
        return self._plan


def two_stage_plan(a1: str, a2: str) -> Plan:
    return Plan(
        title="t",
        summary="s",
        stages=[
            PlannedStage(title="E1", goal="g", subtasks=[PlannedSubtask(title="T1", instructions="d", agent=a1)]),
            PlannedStage(title="E2", goal="g", subtasks=[PlannedSubtask(title="T2", instructions="d", agent=a2)]),
        ],
    )


@pytest.fixture
def sessions(tmp_path):
    return init_db(make_engine(f"sqlite:///{tmp_path / 'test.db'}"))


async def run_one(sessions, planner, agents, prompt="x") -> Task:
    orch = Orchestrator(planner, agents, sessions, retry_delay=0)
    orch.startup()
    task_id = orch.submit(prompt)
    await orch.wait_idle()
    s = sessions()
    return s.get(Task, task_id)


async def test_static_plan_runs_to_completed(sessions):
    task = await run_one(sessions, StaticPlanner(), AgentRegistry([MockAgent("a", 0), MockAgent("b", 0)]))
    assert task.status == TaskStatus.COMPLETED
    assert len(task.stages) == 3
    subtasks = [st for s in task.stages for st in s.subtasks]
    assert {st.assigned_agent for st in subtasks} == {"a", "b"}
    assert all(st.result and len(st.runs) == 1 for st in subtasks)
    assert all(r.status == RunStatus.SUCCEEDED and r.node_id for st in subtasks for r in st.runs)


async def test_context_flows_between_stages_and_unknown_agent_falls_back(sessions):
    agent = ContextAgent()
    task = await run_one(sessions, FixedPlanner(two_stage_plan("ctx", "neexistuje")), AgentRegistry([agent]))
    assert task.status == TaskStatus.COMPLETED
    assert task.stages[1].subtasks[0].assigned_agent == "ctx"
    assert agent.seen[0] == ""
    assert "out:T1" in agent.seen[1]


async def test_retry_creates_new_run(sessions):
    agent = FlakyAgent()
    task = await run_one(sessions, FixedPlanner(two_stage_plan("flaky", "flaky")), AgentRegistry([agent]))
    assert task.status == TaskStatus.COMPLETED
    st = task.stages[0].subtasks[0]
    assert [r.status for r in st.runs] == [RunStatus.FAILED, RunStatus.SUCCEEDED]
    assert st.runs[0].error["kind"] == "rate_limited"
    assert st.attempt_count == 2


async def test_failed_subtask_exhausts_attempts_and_stops_task(sessions):
    bad = FailingAgent()
    task = await run_one(sessions, FixedPlanner(two_stage_plan("bad", "ok")), AgentRegistry([bad, MockAgent("ok", 0)]))
    assert task.status == TaskStatus.FAILED
    st = task.stages[0].subtasks[0]
    assert bad.calls == st.max_attempts == len(st.runs) == 3
    assert task.stages[1].status == StageStatus.PENDING
    with sessions() as s:
        assert s.scalars(select(RunEvent).where(RunEvent.type == "error")).all()


async def test_non_retryable_error_runs_once(sessions):
    bad = FailingAgent(AgentError("auth", "zlý kľúč", retryable=False))
    task = await run_one(sessions, FixedPlanner(two_stage_plan("bad", "bad")), AgentRegistry([bad]))
    assert task.status == TaskStatus.FAILED
    assert bad.calls == 1


async def test_restart_marks_interrupted_work_failed(sessions):
    with sessions() as s:
        task = Task(title="t", prompt="p", status=TaskStatus.RUNNING)
        stage = Stage(seq=1, title="E", status=StageStatus.RUNNING)
        st = Subtask(seq=1, title="T", instructions="i", status="running")
        st.runs.append(Run(attempt=1, agent="a", status=RunStatus.RUNNING))
        stage.subtasks.append(st)
        task.stages.append(stage)
        s.add(task)
        s.commit()
        tid = task.id
    Orchestrator(StaticPlanner(), AgentRegistry([MockAgent("a", 0)]), sessions).startup()
    with sessions() as s:
        task = s.get(Task, tid)
        assert task.status == TaskStatus.FAILED and task.error == INTERRUPTED
        assert task.stages[0].subtasks[0].runs[0].status == RunStatus.FAILED


def test_nodes_registered_from_agents(sessions):
    reg = AgentRegistry([OllamaAgent("ollama:llama3", "llama3", "http://gpu-box.local:11434")])
    orch = Orchestrator(StaticPlanner(), reg, sessions)
    orch.startup()
    with sessions() as s:
        nodes = {n.hostname: n for n in s.scalars(select(Node))}
    assert "gpu-box.local" in nodes
    assert nodes["gpu-box.local"].runtimes["ollama"]["models"] == ["llama3"]
    assert any(n.role == "server" for n in nodes.values())


def test_http_api_persists_across_restart(tmp_path):
    url = f"sqlite:///{tmp_path / 'api.db'}"
    agents = AgentRegistry([MockAgent("m", 0)])
    with TestClient(create_app(planner=StaticPlanner(), agents=agents, db_url=url)) as c:
        assert "Orchestrátor" in c.get("/").text
        assert c.get("/api/info").json()["planner"] == "StaticPlanner"
        r = c.post("/api/tasks", json={"prompt": "test"})
        assert r.status_code == 201
        tid = r.json()["id"]
        for _ in range(100):
            t = c.get(f"/api/tasks/{tid}").json()
            if t["status"] in ("completed", "failed"):
                break
            time.sleep(0.05)
        assert t["status"] == "completed"
        run_id = t["stages"][0]["subtasks"][0]["runs"][0]["id"]
        assert [e["type"] for e in c.get(f"/api/runs/{run_id}/events").json()] == ["status", "status"]
        hb = c.post("/api/nodes/heartbeat", json={"hostname": "win11-pc", "os": "windows"}).json()
        assert hb["role"] == "worker"
        assert c.get("/api/tasks/nope").status_code == 404
        assert c.post("/api/tasks", json={"prompt": ""}).status_code == 422

    with TestClient(create_app(planner=StaticPlanner(), agents=agents, db_url=url)) as c:
        assert c.get(f"/api/tasks/{tid}").json()["status"] == "completed"
        assert "win11-pc" in {n["hostname"] for n in c.get("/api/nodes").json()}


def test_localhost_ollama_belongs_to_server_and_stale_node_is_merged(sessions):
    from orchestrator.agents import local_hostname
    from orchestrator.nodes import register_known_nodes

    with sessions() as s:  # stav zo staršej verzie: samostatný uzol "localhost" s pokusom
        stale = Node(hostname="localhost", os="unknown", role="worker")
        s.add(stale)
        s.flush()
        task = Task(title="t", prompt="p")
        s.add(task)
        s.flush()
        stage = Stage(task_id=task.id, seq=1, title="e")
        s.add(stage)
        s.flush()
        sub = Subtask(stage_id=stage.id, seq=1, title="x", instructions="i", assigned_agent="a")
        s.add(sub)
        s.flush()
        s.add(Run(subtask_id=sub.id, attempt=1, agent="a", node_id=stale.id))
        s.commit()
    agent = OllamaAgent("ollama:m", "m", "http://localhost:11434")
    assert agent.node == local_hostname()
    with sessions() as s:
        ids = register_known_nodes(s, AgentRegistry([agent]))
        hosts = [n.hostname for n in s.scalars(select(Node))]
        assert hosts == [local_hostname()]
        assert s.scalar(select(Run)).node_id == ids[local_hostname()]
        assert s.scalar(select(Node)).runtimes["ollama"]["models"] == ["m"]
