"""HTTP server: REST API + jednoduchá stavová stránka."""

from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select

from .agents import AgentRegistry, claude_backend, registry_from_env
from .config import api_token, env_flag
from .db import init_db, make_engine
from .engine import Orchestrator
from .models import Node, RunEvent, Task
from .nodes import upsert_node
from .planner import ClaudeCLIPlanner, ClaudePlanner, Planner, StaticPlanner
from .schemas import NodeHeartbeat, NodeOut, TaskCreate, TaskOut

STATIC = Path(__file__).parent / "static"


def create_app(
    planner: Planner | None = None,
    agents: AgentRegistry | None = None,
    db_url: str | None = None,
    retry_delay: float = 2.0,
    token: str | None = None,
) -> FastAPI:
    agents = agents or registry_from_env()
    if planner is None:
        backend = claude_backend()
        planner = {"cli": ClaudeCLIPlanner, "api": ClaudePlanner}.get(backend or "", StaticPlanner)()
    token = token if token is not None else api_token()
    sessions = init_db(make_engine(db_url))
    orch = Orchestrator(planner, agents, sessions, retry_delay=retry_delay)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        orch.startup()
        yield

    # /docs a /redoc načítavajú Swagger z CDN – predvolene vypnuté (ORCH_API_DOCS=1 zapne).
    docs = env_flag("ORCH_API_DOCS")
    app = FastAPI(
        title="Orchestrator",
        version="0.2.0",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.state.orch = orch

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        # Ak je nastavený ORCH_API_TOKEN, každé /api/* volanie musí poslať
        # `Authorization: Bearer <token>`. Stránka "/" sama žiadne dáta neobsahuje.
        if token and request.url.path.startswith("/api/"):
            got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            if not secrets.compare_digest(got.encode(), token.encode()):
                return JSONResponse({"detail": "Chýba alebo nesedí prístupový token"}, status_code=401)
        return await call_next(request)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/info")
    async def info() -> dict:
        return {"planner": type(planner).__name__, "agents": agents.names(), "auth": bool(token)}

    @app.get("/api/agents")
    async def list_agents() -> list[dict]:
        return [asdict(a) for a in agents.infos()]

    @app.get("/api/nodes")
    async def list_nodes() -> list[NodeOut]:
        with sessions() as s:
            return [NodeOut.model_validate(n) for n in s.scalars(select(Node).order_by(Node.hostname))]

    @app.post("/api/nodes/heartbeat")
    async def node_heartbeat(hb: NodeHeartbeat) -> NodeOut:
        # GUESS: zatiaľ bez párovania a tokenov (ADR 0001, etapa 2).
        with sessions() as s:
            node = upsert_node(s, hb)
            s.commit()
            orch.node_ids[node.hostname] = node.id
            return NodeOut.model_validate(node)

    @app.post("/api/tasks", status_code=201)
    async def create_task(body: TaskCreate) -> TaskOut:
        task_id = orch.submit(body.prompt, body.priority)
        with sessions() as s:
            return TaskOut.model_validate(s.get(Task, task_id))

    @app.get("/api/tasks")
    async def list_tasks(limit: int = 50) -> list[TaskOut]:
        with sessions() as s:
            q = select(Task).order_by(Task.created_at.desc()).limit(limit)
            return [TaskOut.model_validate(t) for t in s.scalars(q)]

    @app.get("/api/tasks/{task_id}")
    async def get_task(task_id: str) -> TaskOut:
        with sessions() as s:
            task = s.get(Task, task_id)
            if not task:
                raise HTTPException(404, "Úloha neexistuje")
            return TaskOut.model_validate(task)

    @app.get("/api/runs/{run_id}/events")
    async def run_events(run_id: str) -> list[dict]:
        with sessions() as s:
            q = select(RunEvent).where(RunEvent.run_id == run_id).order_by(RunEvent.id)
            return [
                {"id": e.id, "type": e.type, "payload": e.payload, "created_at": e.created_at} for e in s.scalars(q)
            ]

    return app
