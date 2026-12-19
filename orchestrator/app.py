"""HTTP server: REST API + jednoduchá stavová stránka."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from .agents import AgentRegistry, has_claude_credentials, registry_from_env
from .engine import Orchestrator
from .models import Task, TaskCreate
from .planner import ClaudePlanner, Planner, StaticPlanner

STATIC = Path(__file__).parent / "static"


def create_app(planner: Planner | None = None, agents: AgentRegistry | None = None) -> FastAPI:
    agents = agents or registry_from_env()
    if planner is None:
        planner = ClaudePlanner() if has_claude_credentials() else StaticPlanner()
    orch = Orchestrator(planner, agents)

    app = FastAPI(title="Orchestrator", version="0.1.0")
    app.state.orch = orch

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/agents")
    async def list_agents() -> list[dict]:
        return [asdict(a) for a in agents.infos()]

    @app.get("/api/info")
    async def info() -> dict:
        return {"planner": type(planner).__name__, "agents": agents.names()}

    @app.post("/api/tasks", status_code=201)
    async def create_task(body: TaskCreate) -> Task:
        return orch.submit(body.prompt)

    @app.get("/api/tasks")
    async def list_tasks() -> list[Task]:
        return sorted(orch.tasks.values(), key=lambda t: t.created_at, reverse=True)

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> Task:
        task = orch.tasks.get(task_id)
        if not task:
            raise HTTPException(404, "Úloha neexistuje")
        return task

    return app
