"""HTTP server: REST API, stránka úloh a stránka Nastavenia."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import socket
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from . import cli_tools, stats
from . import claude_resume, claude_sessions, cli_tools, conversations, node_hub, session_tasks
from . import settings as cfgmod
from .auth import COOKIE, LoginConfig, LoginThrottle
from .agents import Agent, AgentRegistry, _is_cloud_model, _is_embedding_model, active_registry, candidates_from_settings, local_hostname
from .config import api_token, env_flag
from .db import default_db_url, init_db, make_engine
from .engine import Orchestrator
from .models import Node, RunEvent, Task, now
from .nodes import upsert_node
from .planner import ClaudeCLIPlanner, ClaudePlanner, Planner, StaticPlanner
from .schemas import NodeEnroll, NodeHeartbeat, NodeOut, TaskCreate, TaskOut

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("orchestrator")


class SecretIn(BaseModel):
    value: str = ""


class ResumeIn(BaseModel):
    prompt: str
    permission_mode: str = "default"


class NodeRunIn(ResumeIn):
    cwd: str


class SessionBind(BaseModel):
    node: str = "server"  # "server" alebo id uzla s Node agentom
    sid: str | None = None  # existujúca relácia Claude Code
    cwd: str | None = None  # nová relácia v tomto priečinku (len uzol)


class ConversationIn(BaseModel):
    title: str | None = None
    model: str | None = None
    message: str | None = None  # prvá správa (voliteľná)
    session: SessionBind | None = None  # konverzácia v relácii Claude Code
    permission_mode: str = "default"


class ConversationPatch(BaseModel):
    title: str | None = None
    model: str | None = None
    archived: bool | None = None
    permission_mode: str | None = None


class MessageIn(BaseModel):
    text: str


class LoginIn(BaseModel):
    user: str = ""
    password: str = ""


# Bez prihlásenia dostupné: prihlasovacia stránka, statické súbory (verejný kód z repa)
# a inštalátor Node agenta.
PUBLIC_PATHS = {"/login", "/api/login", "/api/logout"}
PUBLIC_PREFIXES = ("/static/", "/node/")


def _same_origin(request: Request) -> bool:
    """Ochrana pred CSRF pre volania overené cookie: Origin musí byť tento server."""
    origin = request.headers.get("origin")
    if not origin:
        return request.headers.get("sec-fetch-site", "same-origin") in {"same-origin", "none"}
    return origin.split("://", 1)[-1].rstrip("/") == request.headers.get("host", "")


def _protect_sqlite_file(url: str) -> None:
    """Databáza obsahuje aj API kľúče zadané z webu – len pre vlastníka (0600)."""
    if url.startswith("sqlite:///") and ":memory:" not in url:
        p = Path(url.removeprefix("sqlite:///"))
        for f in (p, p.with_name(p.name + "-wal"), p.with_name(p.name + "-shm")):
            try:
                if f.exists():
                    os.chmod(f, 0o600)
            except OSError:
                pass


def create_app(
    planner: Planner | None = None,
    agents: AgentRegistry | None = None,
    db_url: str | None = None,
    retry_delay: float = 2.0,
    token: str | None = None,
    login: LoginConfig | None = None,
    conv_router=None,  # noqa: ANN001 – (Settings, executors) -> Router; pre testy
) -> FastAPI:
    # Ak sú planner/agents odovzdané (testy), nastavenia ich neprepisujú.
    fixed_planner, fixed_agents = planner, agents
    token = token if token is not None else api_token()
    login = login if login is not None else LoginConfig.from_env()
    throttle = LoginThrottle()
    db_url = db_url or default_db_url()
    sessions = init_db(make_engine(db_url))
    _protect_sqlite_file(db_url)
    candidates: list[Agent] = []

    def build() -> tuple[cfgmod.Settings, list[Agent], AgentRegistry, Planner]:
        with sessions() as s:
            cfg, _ = cfgmod.effective(s)
            key = cfgmod.get_secret(s, "anthropic_api_key")
        try:
            cands = [] if fixed_agents else candidates_from_settings(cfg, key)
        except Exception:  # noqa: BLE001 – zlé nastavenie nesmie zhodiť server
            log.exception("Agentov sa nepodarilo zostaviť z nastavení")
            cands = []
        reg = fixed_agents or active_registry(cands, cfg.disabled_agents)
        pl = fixed_planner
        if pl is None:
            try:
                if cfg.claude_backend == "cli":
                    pl = ClaudeCLIPlanner(cfg.claude_model, timeout=cfg.claude_timeout)
                elif cfg.claude_backend == "api":
                    pl = ClaudePlanner(cfg.claude_model, api_key=key)
            except Exception:  # noqa: BLE001
                log.exception("Plánovač sa nepodarilo vytvoriť, použijem šablónový")
            pl = pl or StaticPlanner()
        return cfg, cands, reg, pl

    cfg0, cands0, reg0, planner0 = build()
    candidates[:] = cands0
    orch = Orchestrator(
        planner0, reg0, sessions, retry_delay=retry_delay, max_parallel=cfg0.max_parallel, max_attempts=cfg0.max_attempts
    )

    async def reload() -> None:
        cfg, cands, reg, pl = await asyncio.to_thread(build)
        candidates[:] = cands
        await asyncio.to_thread(orch.reconfigure, pl, reg, cfg.max_parallel, cfg.max_attempts)

    # Pokračovania relácií (server aj uzly) sa zapisujú ako úlohy do stránky Úlohy.
    recorder = session_tasks.SessionTaskRecorder(sessions)
    server_host = local_hostname()

    def record_server_job(job: dict) -> None:
        recorder.record(job, orch.node_ids.get(server_host), server_host, local=True)

    def record_node_jobs(node_id: str, jobs: list[dict]) -> None:
        for job in jobs:
            recorder.record(job, node_id)

    # Trvalé konverzácie: Claude orchestrátor (claude CLI s reláciou) alebo bez AI.
    def current_settings() -> cfgmod.Settings:
        with sessions() as s:
            return cfgmod.effective(s)[0]

    def make_router(cfg: cfgmod.Settings, executors: list) -> conversations.Router:
        if conv_router is not None:
            return conv_router(cfg, executors)
        if cfg.claude_backend == "cli":
            return conversations.CLIRouter(timeout=cfg.claude_timeout)
        # GUESS: Claude API ako orchestrátor konverzácií zatiaľ nie je (história by sa
        # musela posielať celá); bez CLI ide všetko na prvý lokálny model.
        return conversations.StaticRouter(executors)

    resumer = claude_resume.ResumeManager(on_change=record_server_job)
    hub = node_hub.NodeHub(on_jobs=record_node_jobs)

    class SessionRunner(conversations.SessionRunner):
        """Ťah konverzácie v relácii Claude Code: `claude -p --resume` na serveri alebo cez Node agenta."""

        async def run(self, node, sid, cwd, prompt, permission_mode, json_schema, on_start=None):  # noqa: ANN001
            if node == "server":
                return await self._local(sid, prompt, permission_mode, json_schema, on_start)
            return await self._node(node, sid, cwd, prompt, permission_mode, json_schema, on_start)

        async def _local(self, sid, prompt, mode, schema, on_start):  # noqa: ANN001
            if not sid:
                raise RuntimeError("Nová relácia na serveri sa zatiaľ nedá spustiť, len na počítači s Node agentom")
            try:
                job = resumer.start(sid, prompt, mode, schema)
            except claude_resume.ResumeError as e:
                raise RuntimeError(str(e)) from e
            if on_start:
                on_start(job.as_dict())
            try:
                await asyncio.shield(job.task)
            except asyncio.CancelledError:
                if job.status == "running":
                    await resumer.stop(job.key)
                raise
            return job.as_dict()

        async def _node(self, node_id, sid, cwd, prompt, mode, schema, on_start):  # noqa: ANN001
            with sessions() as s:
                node = s.get(Node, node_id)
            if not node or node.token_hash is None:
                raise RuntimeError("Počítač nemá Node agenta")
            args = {"prompt": prompt, "permission_mode": mode, "json_schema": schema}
            kind = "resume" if sid else "run"
            args.update({"sid": sid} if sid else {"cwd": cwd})
            try:
                job = await hub.call(node_id, kind, args)
            except node_hub.NodeCallError as e:
                raise RuntimeError(f"{node.hostname}: {e}") from e
            key = str(job.get("key") or sid)
            hub.live(node_id).jobs[key] = job
            hub.notify(node_id, [job])
            if on_start:
                on_start(job)
            deadline = asyncio.get_running_loop().time() + claude_resume.timeout() + 120
            try:
                while True:
                    await asyncio.sleep(1)
                    j = hub.live(node_id).jobs.get(key)
                    if j and j.get("status") != "running":
                        return j
                    if asyncio.get_running_loop().time() > deadline:
                        raise RuntimeError(f"{node.hostname}: relácia neskončila včas (alebo je počítač offline)")
            except asyncio.CancelledError:
                try:
                    await hub.call(node_id, "stop", {"key": key}, 10)
                except Exception:  # noqa: BLE001
                    pass
                raise

        def current(self, node, key):  # noqa: ANN001
            if node == "server":
                job = resumer.jobs.get(key)
                return job.as_dict() if job else None
            live = hub.nodes.get(node)
            return live.jobs.get(key) if live else None

    convs = conversations.ConversationManager(sessions, orch, current_settings, make_router, SessionRunner())
    def node_for_token(raw: str) -> str | None:
        if not raw:
            return None
        h = node_hub.hash_token(raw)
        with sessions() as s:
            node = s.scalar(select(Node).where(Node.token_hash == h))
            return node.id if node else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        orch.startup()
        convs.startup()
        yield
        await convs.shutdown()
        await resumer.shutdown()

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
    app.state.conversations = convs
    app.state.nodes = hub

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        # Ak je nastavený ORCH_API_TOKEN, každé /api/* volanie musí poslať
        # `Authorization: Bearer <token>`. Stránka "/" sama žiadne dáta neobsahuje.
        path = request.url.path
        if path.startswith("/api/agent/"):
            # Node agent sa preukazuje vlastným tokenom uzla, nie tokenom webu.
            got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            node_id = await asyncio.to_thread(node_for_token, got)
            if not node_id:
                return JSONResponse({"detail": "Neplatný token uzla"}, status_code=401)
            request.state.node_id = node_id
            return await call_next(request)
        public = path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)
        user = login.session_user(request.cookies.get(COOKIE)) if login else None
        request.state.user = user
        if not public and path.startswith("/api/") and (token or login):
            got = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
            bearer_ok = bool(token and got and secrets.compare_digest(got.encode(), token.encode()))
            if not bearer_ok and not user:
                msg = "Treba sa prihlásiť" if login else "Chýba alebo nesedí prístupový token"
                return JSONResponse({"detail": msg, "login": bool(login)}, status_code=401)
            if not bearer_ok and request.method not in {"GET", "HEAD", "OPTIONS"} and not _same_origin(request):
                return JSONResponse({"detail": "Požiadavka z inej stránky bola odmietnutá"}, status_code=403)
        elif path == "/" and login and not user:
            return RedirectResponse("/login", status_code=303)
        resp = await call_next(request)
        # Stránka a jej skripty sa po nasadení novej verzie musia načítať nanovo
        # (prehliadač ich smie mať v cache, ale pred použitím sa opýta servera).
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/login", include_in_schema=False)
    async def login_page(request: Request) -> Response:
        if not login or request.state.user:
            return RedirectResponse("/", status_code=303)
        resp = FileResponse(STATIC / "login.html")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.post("/api/login")
    async def do_login(body: LoginIn, request: Request) -> Response:
        if not login:
            raise HTTPException(404, "Prihlásenie nie je zapnuté (python -m orchestrator set-password)")
        if not _same_origin(request):
            raise HTTPException(403, "Požiadavka z inej stránky bola odmietnutá")
        ip = request.client.host if request.client else "?"
        if throttle.blocked(ip):
            raise HTTPException(429, "Priveľa neúspešných pokusov, skús to o pár minút")
        ok = await asyncio.to_thread(login.check_credentials, body.user, body.password)
        if not ok:
            throttle.fail(ip)
            await asyncio.sleep(0.5)
            raise HTTPException(401, "Nesprávne meno alebo heslo")
        throttle.reset(ip)
        resp = JSONResponse({"ok": True, "user": login.user})
        https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        resp.set_cookie(COOKIE, login.issue(), max_age=login.max_age, httponly=True, samesite="lax", secure=https, path="/")
        return resp

    @app.post("/api/logout")
    async def do_logout() -> Response:
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.get("/api/info")
    async def info(request: Request) -> dict:
        return {
            "planner": type(orch.planner).__name__, "agents": orch.agents.names(), "auth": bool(token or login),
            "user": getattr(request.state, "user", None), "login": bool(login),
        }

    @app.get("/api/agents")
    async def list_agents() -> list[dict]:
        return [asdict(a) for a in orch.agents.infos()]

    # --- Štatistiky ------------------------------------------------------

    @app.get("/api/stats")
    async def get_stats(days: int = 30, tz_offset: int = 0) -> dict:
        """days=0 = celé obdobie; tz_offset = posun miestneho času voči UTC v minútach."""
        if not 0 <= days <= 3650 or not -900 <= tz_offset <= 900:
            raise HTTPException(422, "Neplatný rozsah")
        with sessions() as s:
            return await asyncio.to_thread(stats.compute, s, days or None, tz_offset)

    # --- Nastavenia ------------------------------------------------------

    def settings_view() -> dict:
        with sessions() as s:
            cfg, sources = cfgmod.effective(s)
            secret_state = cfgmod.secret_status(s)
        active = set(orch.agents.names())
        known = {a.name: a for a in candidates}
        for a in orch.agents._agents.values():  # noqa: SLF001
            known.setdefault(a.name, a)
        agent_rows = [
            {**asdict(a.info()), "enabled": a.name in active, "disabled_by_user": a.name in cfg.disabled_agents}
            for a in known.values()
        ]
        env_file = os.getenv("ORCH_ENV_FILE") or ".env"
        return {
            "values": cfg.model_dump(mode="json"),
            "sources": sources,
            "env": cfgmod.env_defaults(),
            "secrets": secret_state,
            "agents": agent_rows,
            "planner": type(orch.planner).__name__,
            "fixed": fixed_agents is not None,
            "server": {
                "hostname": os.getenv("ORCH_HOSTNAME") or socket.gethostname(),
                "host": os.getenv("ORCH_HOST", "127.0.0.1"),
                "port": int(os.getenv("ORCH_PORT", "8000")),
                "token": bool(token),
                "login_user": login.user if login else None,
                "env_file": str(Path(env_file).expanduser().resolve()),
                "env_file_exists": Path(env_file).expanduser().is_file(),
                "db": db_url,
                "api_docs": env_flag("ORCH_API_DOCS"),
            },
        }

    @app.get("/api/settings")
    async def get_settings() -> dict:
        return settings_view()

    @app.put("/api/settings")
    async def put_settings(patch: cfgmod.SettingsPatch) -> dict:
        with sessions() as s:
            cfg, _ = cfgmod.effective(s)
            try:  # over celý výsledok skôr, než sa niečo uloží
                cfgmod.Settings.model_validate({**cfg.model_dump(), **patch.model_dump(exclude_none=True)})
            except ValidationError as e:
                raise HTTPException(422, e.errors(include_url=False, include_context=False)) from e
            cfgmod.save(s, patch)
        await reload()
        return settings_view()

    @app.delete("/api/settings/{key}")
    async def reset_setting(key: str) -> dict:
        if key not in cfgmod.Settings.model_fields:
            raise HTTPException(404, "Neznáme nastavenie")
        with sessions() as s:
            cfgmod.reset(s, key)
        await reload()
        return settings_view()

    @app.put("/api/secrets/{name}")
    async def put_secret(name: str, body: SecretIn) -> dict:
        if name not in cfgmod.SECRETS:
            raise HTTPException(404, "Neznámy kľúč")
        with sessions() as s:
            cfgmod.set_secret(s, name, body.value)
        _protect_sqlite_file(db_url)
        await reload()
        return settings_view()

    @app.get("/api/ollama/probe")
    async def ollama_probe(url: str) -> dict:
        """Otestuje Ollama host a vráti jeho modely (aj cloud/embedding, s príznakom)."""
        try:
            url = cfgmod.OllamaHost(url=url).url
        except ValidationError as e:
            raise HTTPException(422, "Neplatná URL") from e
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.get(f"{url}/api/tags")
                r.raise_for_status()
                v = await c.get(f"{url}/api/version")
                version = v.json().get("version") if v.status_code == 200 else None
        except (httpx.HTTPError, ValueError) as e:
            return {"ok": False, "url": url, "error": str(e) or type(e).__name__, "models": []}
        models = [
            {
                "name": m.get("name", ""),
                "size": m.get("size"),
                "parameter_size": (m.get("details") or {}).get("parameter_size"),
                "cloud": _is_cloud_model(m.get("name", ""), m),
                "embedding": _is_embedding_model(m.get("name", ""), m),
            }
            for m in r.json().get("models", [])
            if m.get("name")
        ]
        return {"ok": True, "url": url, "version": version, "models": models}

    # --- CLI nástroje predplatného (claude, codex, gemini) -----------------

    @app.get("/api/cli")
    async def cli_status() -> list[dict]:
        return await cli_tools.all_status()

    @app.get("/api/cli/{name}")
    async def cli_status_one(name: str) -> dict:
        if name not in cli_tools.TOOLS:
            raise HTTPException(404, "Neznámy nástroj")
        return await cli_tools.tool_status(name)

    @app.post("/api/cli/{name}/login")
    async def cli_login(name: str) -> dict:
        """Otvorí na serveri Terminál s oficiálnym prihlásením (napr. `claude auth login`)."""
        if name not in cli_tools.TOOLS:
            raise HTTPException(404, "Neznámy nástroj")
        return _launch(name, "login")

    @app.post("/api/cli/{name}/install")
    async def cli_install(name: str) -> dict:
        """Otvorí na serveri Terminál s oficiálnou (pre)inštaláciou CLI."""
        if name not in cli_tools.TOOLS:
            raise HTTPException(404, "Neznámy nástroj")
        return _launch(name, "install")

    def _launch(name: str, action: str) -> dict:
        try:
            return cli_tools.launch_login(name, action)
        except cli_tools.LoginLaunchError as e:
            tool = cli_tools.TOOLS[name]
            cmd = tool.install_hint if action == "install" else " ".join([name, *tool.login_args])
            raise HTTPException(409, {"message": str(e), "command": cmd}) from e

    # --- Relácie Claude Code na serveri (len na čítanie) -------------------

    session_index = claude_sessions.SessionIndex()

    @app.get("/api/claude-sessions")
    async def claude_session_list(limit: int = 50) -> dict:
        """Prehľad lokálnych relácií Claude Code z ~/.claude/projects. Nič neodchádza mimo server."""
        if not claude_sessions.enabled():
            return {"available": False, "disabled": True, "sessions": [], "total": 0}
        limit = max(1, min(limit, 500))
        data = await asyncio.to_thread(session_index.list, limit)
        return claude_resume.annotate_sessions(data, resumer)

    def _resume_err(e: claude_resume.ResumeError) -> HTTPException:
        return HTTPException(e.status, str(e))

    @app.get("/api/claude-sessions/{sid}/history")
    async def claude_session_history(sid: str, limit: int = 40) -> dict:
        """Posledné správy relácie (zadania a texty odpovedí), čítané len na serveri."""
        if not claude_sessions.enabled():
            raise HTTPException(403, "Prehľad relácií je vypnutý")
        try:
            return await asyncio.to_thread(claude_resume.history, sid, max(1, min(limit, 200)))
        except claude_resume.ResumeError as e:
            raise _resume_err(e) from e

    @app.post("/api/claude-sessions/{sid}/resume", status_code=202)
    async def claude_session_resume(sid: str, body: ResumeIn) -> dict:
        """Pokračuje v neaktívnej relácii cez `claude -p --resume` v jej priečinku."""
        try:
            return resumer.start(sid, body.prompt, body.permission_mode).as_dict()
        except claude_resume.ResumeError as e:
            raise _resume_err(e) from e

    @app.get("/api/claude-sessions/{sid}/resume")
    async def claude_session_resume_state(sid: str) -> dict:
        job = resumer.get(sid)
        return {"job": job.as_dict() if job else None}

    @app.post("/api/claude-sessions/{sid}/resume/stop")
    async def claude_session_resume_stop(sid: str) -> dict:
        try:
            return (await resumer.stop(sid)).as_dict()
        except claude_resume.ResumeError as e:
            raise _resume_err(e) from e

    # --- Uzly a Node agenti ------------------------------------------------

    def node_out(n: Node) -> dict:
        out = NodeOut.model_validate(n).model_dump(mode="json")
        out["paired"] = n.token_hash is not None
        out["live"] = hub.public(n.id)
        return out

    @app.get("/api/nodes")
    async def list_nodes() -> list[dict]:
        with sessions() as s:
            return [node_out(n) for n in s.scalars(select(Node).order_by(Node.hostname))]

    @app.post("/api/nodes/heartbeat")
    async def node_heartbeat(hb: NodeHeartbeat) -> NodeOut:
        # Staršie ručné hlásenie uzla (bez Node agenta), chránené tokenom webu.
        with sessions() as s:
            node = upsert_node(s, hb)
            s.commit()
            orch.node_ids[node.hostname] = node.id
            return NodeOut.model_validate(node)

    @app.post("/api/nodes/enroll", status_code=201)
    async def node_enroll(body: NodeEnroll) -> dict:
        """Vytvorí (alebo obnoví) token Node agenta pre počítač. Token sa ukáže len raz."""
        tok = node_hub.new_token()
        with sessions() as s:
            node = s.scalar(select(Node).where(Node.hostname == body.hostname))
            if node is None:
                node = Node(hostname=body.hostname, os="unknown", role="worker")
                s.add(node)
            if node.role == "server":
                raise HTTPException(409, "Server nepotrebuje Node agenta")
            node.token_hash = node_hub.hash_token(tok)
            s.commit()
            hub.forget(node.id)  # starý agent sa so starým tokenom už neprihlási
            orch.node_ids[node.hostname] = node.id
            return {"node": node_out(node), "token": tok}

    @app.delete("/api/nodes/{node_id}/token")
    async def node_unpair(node_id: str) -> dict:
        with sessions() as s:
            node = s.get(Node, node_id)
            if not node:
                raise HTTPException(404, "Uzol neexistuje")
            node.token_hash = None
            s.commit()
            hub.forget(node_id)
            return node_out(node)

    # Inštalátor a balík agenta: verejný kód z repa, bez tajomstiev (token zadáva používateľ).
    @app.get("/node/install.sh", include_in_schema=False)
    async def node_install_script() -> PlainTextResponse:
        return PlainTextResponse(node_hub.install_script(), media_type="text/x-shellscript")

    @app.get("/node/agent.tar.gz", include_in_schema=False)
    async def node_agent_bundle() -> Response:
        return Response(node_hub.agent_bundle(), media_type="application/gzip")

    # --- API pre Node agenta (token uzla) ---

    @app.post("/api/agent/heartbeat")
    async def agent_heartbeat(request: Request) -> dict:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(422, "Čakám objekt")
        node_id = request.state.node_id
        hub.heartbeat(node_id, payload)
        with sessions() as s:
            node = s.get(Node, node_id)
            if isinstance(payload.get("os"), str):
                node.os = payload["os"][:32]
            if isinstance(payload.get("agent_version"), str):
                node.agent_version = payload["agent_version"][:32]
            node.last_seen_at = now()
            s.commit()
            return {"node_id": node_id, "hostname": node.hostname, "interval": 10}

    @app.get("/api/agent/commands")
    async def agent_commands(request: Request, wait: float = 25) -> dict:
        return {"commands": await hub.next_commands(request.state.node_id, wait)}

    @app.post("/api/agent/commands/{cid}/result")
    async def agent_command_result(cid: str, request: Request) -> dict:
        return {"accepted": hub.resolve(request.state.node_id, cid, await request.json())}

    @app.post("/api/agent/jobs")
    async def agent_jobs(request: Request) -> dict:
        body = await request.json()
        hub.set_jobs(request.state.node_id, body.get("jobs") if isinstance(body, dict) else None)
        return {"ok": True}

    # --- Relácie a úlohy na uzle (rovnaký tvar ako /api/claude-sessions servera) ---

    def _node_or_404(node_id: str) -> Node:
        with sessions() as s:
            node = s.get(Node, node_id)
        if not node or node.token_hash is None:
            raise HTTPException(404, "Počítač nemá Node agenta")
        return node

    async def _node_call(node_id: str, kind: str, args: dict, timeout: float = node_hub.CALL_TIMEOUT) -> object:
        _node_or_404(node_id)
        try:
            return await hub.call(node_id, kind, args, timeout)
        except node_hub.NodeCallError as e:
            raise HTTPException(e.status, str(e)) from e

    @app.get("/api/nodes/{node_id}/claude-sessions")
    async def node_sessions(node_id: str) -> dict:
        node = _node_or_404(node_id)
        live = hub.nodes.get(node_id)
        base = {"node": {"id": node.id, "hostname": node.hostname, **hub.public(node_id)}}
        if not live or live.sessions is None:
            return {**base, "available": False, "offline": True, "sessions": [], "total": 0}
        data = {**live.sessions, **base, "sessions": [dict(x) for x in live.sessions.get("sessions", [])]}
        for s in data["sessions"]:  # čerstvejší stav úloh, než je v poslednom heartbeate
            job = live.jobs.get(s["id"])
            if job:
                s["resume_status"] = job.get("status")
                if job.get("status") == "running":
                    s["state"], s["resumable"] = "active", False
            if not live.online:
                s["resumable"] = False
        return data

    @app.get("/api/nodes/{node_id}/claude-sessions/{sid}/history")
    async def node_session_history(node_id: str, sid: str, limit: int = 40) -> dict:
        return await _node_call(node_id, "history", {"sid": sid, "limit": max(1, min(limit, 200))})

    @app.post("/api/nodes/{node_id}/claude-sessions/{sid}/resume", status_code=202)
    async def node_session_resume(node_id: str, sid: str, body: ResumeIn) -> dict:
        job = await _node_call(node_id, "resume", {"sid": sid, **body.model_dump()})
        hub.live(node_id).jobs[sid] = job
        hub.notify(node_id, [job])
        return job

    @app.get("/api/nodes/{node_id}/claude-sessions/{sid}/resume")
    async def node_session_resume_state(node_id: str, sid: str) -> dict:
        _node_or_404(node_id)
        live = hub.nodes.get(node_id)
        return {"job": live.jobs.get(sid) if live else None}

    @app.post("/api/nodes/{node_id}/claude-sessions/{sid}/resume/stop")
    async def node_session_resume_stop(node_id: str, sid: str) -> dict:
        return await _node_call(node_id, "stop", {"key": sid})

    @app.get("/api/nodes/{node_id}/runs")
    async def node_runs(node_id: str) -> dict:
        _node_or_404(node_id)
        live = hub.nodes.get(node_id)
        jobs = [j for j in (live.jobs.values() if live else []) if j.get("kind") == "new"]
        return {"jobs": sorted(jobs, key=lambda j: j.get("started_at") or 0, reverse=True)}

    @app.post("/api/nodes/{node_id}/runs", status_code=202)
    async def node_run(node_id: str, body: NodeRunIn) -> dict:
        """Nová relácia Claude Code na uzle v povolenom priečinku (claude -p)."""
        job = await _node_call(node_id, "run", body.model_dump())
        hub.live(node_id).jobs[job["key"]] = job
        hub.notify(node_id, [job])
        return job

    @app.post("/api/nodes/{node_id}/runs/{key}/stop")
    async def node_run_stop(node_id: str, key: str) -> dict:
        return await _node_call(node_id, "stop", {"key": key})

    # --- Konverzácie ---------------------------------------------------------

    def _conv_err(e: conversations.ConversationError) -> HTTPException:
        return HTTPException(e.status, str(e))

    @app.get("/api/conversations")
    async def conversation_list(archived: bool = False) -> list[dict]:
        return await asyncio.to_thread(convs.list, archived)

    @app.post("/api/conversations", status_code=201)
    async def conversation_create(body: ConversationIn) -> dict:
        try:
            if body.session:
                if body.session.node != "server":
                    _node_or_404(body.session.node)
                elif not body.session.sid:
                    raise HTTPException(400, "Nová relácia sa dá začať len na počítači s Node agentom")
                else:  # priečinok relácie na serveri zistíme sami
                    f = claude_resume.session_file(body.session.sid)
                    body.session.cwd = (await asyncio.to_thread(claude_resume.session_cwd, f) if f else None) or body.session.cwd
                cid = convs.for_session(body.session.node, body.session.sid, body.session.cwd, body.title, body.permission_mode)
            else:
                cid = convs.create(body.title, body.model)
        except conversations.ConversationError as e:
            raise _conv_err(e) from e
        if body.message and body.message.strip():
            try:
                convs.send(cid, body.message)
            except conversations.ConversationError as e:
                raise _conv_err(e) from e
        return convs.get(cid)

    @app.get("/api/conversations/{cid}")
    async def conversation_get(cid: str, after: int = 0) -> dict:
        try:
            return convs.get(cid, max(0, after))
        except conversations.ConversationError as e:
            raise _conv_err(e) from e

    @app.patch("/api/conversations/{cid}")
    async def conversation_patch(cid: str, body: ConversationPatch) -> dict:
        try:
            return convs.update(cid, body.title, body.model, body.archived, body.permission_mode)
        except conversations.ConversationError as e:
            raise _conv_err(e) from e

    @app.delete("/api/conversations/{cid}", status_code=204)
    async def conversation_delete(cid: str) -> Response:
        try:
            convs.delete(cid)
        except conversations.ConversationError as e:
            raise _conv_err(e) from e
        return Response(status_code=204)

    @app.post("/api/conversations/{cid}/messages", status_code=202)
    async def conversation_send(cid: str, body: MessageIn) -> dict:
        try:
            return convs.send(cid, body.text)
        except conversations.ConversationError as e:
            raise _conv_err(e) from e

    @app.post("/api/conversations/{cid}/stop")
    async def conversation_stop(cid: str) -> dict:
        try:
            await convs.stop(cid)
        except conversations.ConversationError as e:
            raise _conv_err(e) from e
        return convs.get(cid)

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
