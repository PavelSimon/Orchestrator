"""Spojenie servera s Node agentmi na ďalších počítačoch v LAN.

Agent sa pripája sám (odchádzajúce HTTP z uzla), autentifikuje sa tokenom uzla
a server mu príkazy odovzdáva cez dlhé dotazovanie (long-poll). Stav uzlov (relácie,
bežiace úlohy) sa drží **len v pamäti servera**; do databázy ide iba záznam uzla
(meno, OS, verzia agenta, čas posledného spojenia a hash tokenu).

Token uzla vznikne na stránke Nastavenia, ukáže sa raz a server si nechá len jeho
SHA-256. Zneplatnením tokenu sa agent odpojí.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import secrets
import tarfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

ONLINE_SECONDS = 35  # uzol je online, ak sa ozval za posledných N sekúnd
CALL_TIMEOUT = 20.0
MAX_QUEUE = 50

# Moduly, ktoré agent potrebuje (len štandardná knižnica).
AGENT_MODULES = ("__init__.py", "config.py", "claude_cli.py", "claude_sessions.py", "claude_resume.py", "node_agent.py")
PKG_DIR = Path(__file__).parent


class NodeCallError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def new_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class NodeLive:
    info: dict = field(default_factory=dict)  # posledný heartbeat bez relácií a úloh
    sessions: dict | None = None
    jobs: dict[str, dict] = field(default_factory=dict)  # kľúč úlohy -> stav
    last_seen: float = 0.0
    queue: list[dict] = field(default_factory=list)
    event: asyncio.Event = field(default_factory=asyncio.Event)
    pending: dict[str, asyncio.Future] = field(default_factory=dict)

    @property
    def online(self) -> bool:
        return time.time() - self.last_seen < ONLINE_SECONDS


class NodeHub:
    def __init__(self, on_jobs=None) -> None:
        self.nodes: dict[str, NodeLive] = {}
        # Volá sa s (node_id, [stav úlohy]) pri každom hlásení úloh z uzla (zápis do Úloh).
        self.on_jobs = on_jobs

    def live(self, node_id: str) -> NodeLive:
        return self.nodes.setdefault(node_id, NodeLive())

    def seen(self, node_id: str) -> NodeLive:
        n = self.live(node_id)
        n.last_seen = time.time()
        return n

    def forget(self, node_id: str) -> None:
        n = self.nodes.pop(node_id, None)
        if n:
            for f in n.pending.values():
                if not f.done():
                    f.set_exception(NodeCallError(410, "Uzol bol odpojený"))
            n.event.set()

    def heartbeat(self, node_id: str, payload: dict) -> NodeLive:
        n = self.seen(node_id)
        sessions = payload.get("sessions")
        n.sessions = sessions if isinstance(sessions, dict) else None
        self.set_jobs(node_id, payload.get("jobs"))
        n.info = {k: v for k, v in payload.items() if k not in ("sessions", "jobs")}
        return n

    def set_jobs(self, node_id: str, jobs: object) -> None:
        if isinstance(jobs, list):
            n = self.seen(node_id)
            n.jobs = {str(j.get("key") or j.get("session_id")): j for j in jobs if isinstance(j, dict)}
            self.notify(node_id, list(n.jobs.values()))

    def notify(self, node_id: str, jobs: list[dict]) -> None:
        if self.on_jobs:
            try:
                self.on_jobs(node_id, jobs)
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).exception("on_jobs zlyhal")

    def public(self, node_id: str) -> dict:
        """Stav uzla pre web (bez relácií)."""
        n = self.nodes.get(node_id)
        if not n:
            return {"online": False, "connected": False}
        info = n.info
        sess = n.sessions or {}
        return {
            "online": n.online,
            "connected": bool(info),
            "last_seen": n.last_seen or None,
            "reported_hostname": info.get("hostname"),
            "python": info.get("python"),
            "claude": info.get("claude"),
            "workdirs": info.get("workdirs") or [],
            "home": info.get("home"),
            "sessions_total": sess.get("total"),
            "sessions_active": sum(1 for s in sess.get("sessions", []) if s.get("state") == "active"),
            "jobs_running": sum(1 for j in n.jobs.values() if j.get("status") == "running"),
        }

    # --- príkazy ------------------------------------------------------------

    async def call(self, node_id: str, kind: str, args: dict | None = None, timeout: float = CALL_TIMEOUT) -> object:
        """Pošle príkaz agentovi a počká na odpoveď. Chyba agenta -> NodeCallError."""
        n = self.nodes.get(node_id)
        if not n or not n.online:
            raise NodeCallError(503, "Počítač je offline (Node agent sa neozval)")
        if len(n.queue) >= MAX_QUEUE:
            raise NodeCallError(429, "Príliš veľa čakajúcich príkazov pre tento počítač")
        cid = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        n.pending[cid] = fut
        n.queue.append({"id": cid, "type": kind, "args": args or {}})
        n.event.set()
        try:
            res = await asyncio.wait_for(fut, timeout)
        except TimeoutError as e:
            n.queue[:] = [c for c in n.queue if c["id"] != cid]
            raise NodeCallError(504, "Počítač neodpovedal včas") from e
        finally:
            n.pending.pop(cid, None)
        if not isinstance(res, dict) or not res.get("ok"):
            err = res if isinstance(res, dict) else {}
            status = err.get("status")
            raise NodeCallError(status if isinstance(status, int) and 400 <= status < 600 else 502,
                                str(err.get("error") or "Chyba na uzle"))  # fmt: skip
        return res.get("data")

    async def next_commands(self, node_id: str, wait: float) -> list[dict]:
        n = self.seen(node_id)
        if not n.queue:
            n.event.clear()
            try:
                await asyncio.wait_for(n.event.wait(), max(0.0, min(wait, 30.0)))
            except TimeoutError:
                pass
        n = self.seen(node_id)
        out, n.queue[:] = list(n.queue), []
        return out

    def resolve(self, node_id: str, cid: str, result: object) -> bool:
        n = self.seen(node_id)
        fut = n.pending.get(cid)
        if fut is None or fut.done():
            return False
        fut.set_result(result)
        return True


_bundle: bytes | None = None


def agent_bundle() -> bytes:
    """tar.gz s modulmi agenta (rovnaká verzia ako server), pre inštalátor."""
    global _bundle
    if _bundle is None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name in AGENT_MODULES:
                data = (PKG_DIR / name).read_bytes()
                ti = tarfile.TarInfo(f"orchestrator/{name}")
                ti.size, ti.mode, ti.mtime = len(data), 0o644, int(time.time())
                tar.addfile(ti, io.BytesIO(data))
        _bundle = buf.getvalue()
    return _bundle


def install_script() -> str:
    return (PKG_DIR / "node_install.sh").read_text(encoding="utf-8")
