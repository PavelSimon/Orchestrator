"""Node agent: malý proces na ďalšom počítači v LAN.

Agent sa **sám pripája na server** orchestrátora (len odchádzajúce HTTP spojenie,
na uzle sa nič neotvára) a:

- každých pár sekúnd ohlási stav uzla a jeho relácie Claude Code (rovnaký čítač
  ako stránka Relácie na serveri, ``claude_sessions``);
- cez dlhé dotazovanie (long-poll) preberá príkazy zo servera: história relácie,
  pokračovanie v neaktívnej relácii (``claude -p --resume``), nová relácia
  v povolenom priečinku (``claude -p``) a zastavenie;
- priebeh bežiacich úloh posiela späť na server.

Claude Code sa spúšťa **oficiálne, nemodifikované** a prihlásené lokálne na uzle
(``claude auth login`` urobí používateľ sám); agent tokeny Claude nečíta ani
neposiela. Dáta relácií idú len na server orchestrátora a agent odmietne server
mimo LAN (súkromné, loopback a link-local adresy), pokiaľ to výslovne nepovolíš.

Agent používa len štandardnú knižnicu Pythonu (3.11+), takže inštalácia nepotrebuje
pip ani prístup na internet. Konfigurácia (premenné prostredia alebo súbor
``~/.config/orchestrator-node/env``):

- ``ORCH_SERVER_URL``   adresa servera, napr. ``http://mac.local:8000``
- ``ORCH_NODE_TOKEN``   token uzla zo stránky Nastavenia na serveri
- ``ORCH_NODE_WORKDIRS`` priečinky pre nové relácie (oddelené ``:`` alebo čiarkou),
  predvolene domovský priečinok; prázdna hodnota ``-`` nové relácie zakáže
- ``ORCH_NODE_NAME``    zobrazované meno uzla (predvolene hostname)
- ``ORCH_NODE_ALLOW_REMOTE=1`` povolí server mimo LAN (neodporúča sa)

Spustenie: ``python3 -m orchestrator.node_agent`` (``--check`` len overí spojenie).
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import os
import platform
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__
from . import claude_resume as cr
from . import claude_sessions as cs
from .claude_cli import claude_bin, cli_env
from .config import env_flag, load_env_file

log = logging.getLogger("orchestrator.node")

DEFAULT_ENV_FILE = "~/.config/orchestrator-node/env"
HEARTBEAT_SECONDS = 10.0
POLL_WAIT = 25  # s, ako dlho server drží dlhé dotazovanie
SESSION_LIMIT = 100


class ServerError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def local_os() -> str:
    return {"Darwin": "macos", "Windows": "windows", "Linux": "linux"}.get(platform.system(), platform.system().lower())


def workdirs() -> list[Path]:
    raw = os.getenv("ORCH_NODE_WORKDIRS")
    if raw is None or not raw.strip():
        return [Path.home()]
    if raw.strip() == "-":
        return []
    parts = [p.strip() for chunk in raw.split(",") for p in chunk.split(os.pathsep)]
    return [Path(p).expanduser() for p in parts if p]


def check_lan_url(url: str) -> str:
    """Vráti normalizovanú URL servera; ak nie je v LAN, vyhodí ValueError."""
    u = urllib.parse.urlparse(url.strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"Neplatná adresa servera: {url!r} (čakám napr. http://mac.local:8000)")
    if env_flag("ORCH_NODE_ALLOW_REMOTE"):
        return url.strip().rstrip("/")
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except OSError as e:
        raise ConnectionError(f"Server {u.hostname} sa nedá nájsť: {e}") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not (ip.is_private or ip.is_loopback or ip.is_link_local):
            raise ValueError(
                f"Server {u.hostname} ({ip}) nie je v lokálnej sieti. Dáta relácií smú ísť len na server v LAN "
                "(ORCH_NODE_ALLOW_REMOTE=1 to obíde)."
            )
    return url.strip().rstrip("/")


class Client:
    """Minimálny HTTP klient (urllib), aby agent nepotreboval žiadne balíky."""

    def __init__(self, base_url: str, token: str) -> None:
        self.base = base_url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, body: dict | None = None, timeout: float = 15) -> dict:
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        req.add_header("User-Agent", f"orchestrator-node/{__version__}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 – URL overená v check_lan_url
                raw = r.read()
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read()).get("detail")
            except (ValueError, AttributeError, OSError):
                detail = None
            raise ServerError(e.code, str(detail or e.reason)) from e
        return json.loads(raw) if raw else {}

    async def call(self, method: str, path: str, body: dict | None = None, timeout: float = 15) -> dict:
        return await asyncio.to_thread(self.request, method, path, body, timeout)


def claude_version() -> str | None:
    try:
        out = subprocess.run(
            [claude_bin(), "--version"], capture_output=True, text=True, timeout=20, env=cli_env(), check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return (out.stdout or "").strip().splitlines()[0][:80] if out.returncode == 0 and out.stdout.strip() else None


class Agent:
    def __init__(self, client: Client, name: str | None = None) -> None:
        self.client = client
        self.name = name or os.getenv("ORCH_NODE_NAME") or socket.gethostname()
        self.index = cs.SessionIndex()
        self.resumer = cr.ResumeManager()
        self.claude: dict = {}
        self._claude_checked = 0.0
        self._reported: str | None = None
        self._wake = asyncio.Event()

    # --- stav ------------------------------------------------------------

    def _claude_info(self) -> dict:
        if time.time() - self._claude_checked > 600:
            self._claude_checked = time.time()
            self.claude = {"bin": claude_bin(), "version": claude_version()}
        return self.claude

    def snapshot(self) -> dict:
        sessions: dict
        if cs.enabled():
            sessions = cr.annotate_sessions(self.index.list(SESSION_LIMIT), self.resumer)
        else:
            sessions = {"available": False, "disabled": True, "sessions": [], "total": 0}
        return {
            "hostname": self.name,
            "os": local_os(),
            "agent_version": __version__,
            "python": platform.python_version(),
            "claude": self._claude_info(),
            "workdirs": [str(p) for p in workdirs()],
            "home": str(Path.home()),
            "sessions": sessions,
            "jobs": self.jobs(),
        }

    def jobs(self) -> list[dict]:
        return [j.as_dict() for j in self.resumer.jobs.values()]

    # --- príkazy zo servera ------------------------------------------------

    async def handle(self, cmd: dict) -> dict:
        kind, args = cmd.get("type"), cmd.get("args") or {}
        try:
            if kind == "ping":
                data: object = {"pong": True}
            elif kind == "history":
                data = await asyncio.to_thread(cr.history, str(args.get("sid", "")), int(args.get("limit", 40)))
            elif kind == "resume":
                data = self.resumer.start(
                    str(args.get("sid", "")), str(args.get("prompt", "")), str(args.get("permission_mode", "default")),
                    args.get("json_schema"),
                ).as_dict()
            elif kind == "run":
                data = self.resumer.start_new(
                    str(args.get("cwd", "")),
                    str(args.get("prompt", "")),
                    str(args.get("permission_mode", "default")),
                    workdirs(),
                    args.get("json_schema"),
                ).as_dict()
            elif kind == "stop":
                data = (await self.resumer.stop(str(args.get("key", "")))).as_dict()
            else:
                return {"ok": False, "status": 400, "error": f"Neznámy príkaz: {kind}"}
        except cr.ResumeError as e:
            return {"ok": False, "status": e.status, "error": str(e)}
        except Exception as e:  # noqa: BLE001 – chyba príkazu nesmie zhodiť agenta
            log.exception("Príkaz %s zlyhal", kind)
            return {"ok": False, "status": 500, "error": f"{type(e).__name__}: {e}"}
        self._wake.set()  # pošli stav úloh hneď
        return {"ok": True, "data": data}

    # --- slučky ------------------------------------------------------------

    async def heartbeat(self) -> dict:
        snap = await asyncio.to_thread(self.snapshot)
        resp = await self.client.call("POST", "/api/agent/heartbeat", snap)
        self._reported = json.dumps(snap["jobs"], sort_keys=True, default=str)
        return resp

    async def heartbeat_loop(self) -> None:
        delay = HEARTBEAT_SECONDS
        while True:
            try:
                resp = await self.heartbeat()
                delay = float(resp.get("interval") or HEARTBEAT_SECONDS)
            except ServerError as e:
                log.warning("Server odmietol heartbeat (%s): %s", e.status, e)
                delay = 60 if e.status == 401 else HEARTBEAT_SECONDS
            except (OSError, ValueError) as e:
                log.warning("Server nedostupný: %s", e)
                delay = HEARTBEAT_SECONDS
            await asyncio.sleep(delay)

    async def jobs_loop(self) -> None:
        """Kým niečo beží, posiela priebeh každú ~sekundu (len pri zmene)."""
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), 1.0)
            except TimeoutError:
                pass
            self._wake.clear()
            jobs = self.jobs()
            dump = json.dumps(jobs, sort_keys=True, default=str)
            if dump == self._reported:
                continue
            try:
                await self.client.call("POST", "/api/agent/jobs", {"jobs": jobs})
                self._reported = dump
            except (ServerError, OSError, ValueError) as e:
                log.debug("Priebeh sa nepodarilo poslať: %s", e)
                await asyncio.sleep(3)

    async def command_loop(self) -> None:
        while True:
            try:
                resp = await self.client.call("GET", f"/api/agent/commands?wait={POLL_WAIT}", timeout=POLL_WAIT + 15)
            except ServerError as e:
                log.warning("Príkazy sa nedajú prevziať (%s): %s", e.status, e)
                await asyncio.sleep(60 if e.status == 401 else 5)
                continue
            except (OSError, ValueError) as e:
                log.debug("Dlhé dotazovanie prerušené: %s", e)
                await asyncio.sleep(5)
                continue
            for cmd in resp.get("commands", []):
                asyncio.create_task(self._answer(cmd))

    async def _answer(self, cmd: dict) -> None:
        result = await self.handle(cmd)
        try:
            await self.client.call("POST", f"/api/agent/commands/{urllib.parse.quote(str(cmd.get('id')))}/result", result)
        except (ServerError, OSError, ValueError) as e:
            log.warning("Výsledok príkazu sa nepodarilo poslať: %s", e)

    async def run(self) -> None:
        log.info("Node agent %s (%s) sa pripája na %s", self.name, __version__, self.client.base)
        try:
            await asyncio.gather(self.heartbeat_loop(), self.command_loop(), self.jobs_loop())
        finally:
            await self.resumer.shutdown()


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Node agent orchestrátora (relácie Claude Code na tomto počítači)")
    p.add_argument("--check", action="store_true", help="len over spojenie so serverom a skonči")
    args = p.parse_args(argv)
    if not os.getenv("ORCH_ENV_FILE"):
        os.environ["ORCH_ENV_FILE"] = os.path.expanduser(DEFAULT_ENV_FILE)
    load_env_file()
    logging.basicConfig(level=os.getenv("ORCH_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(message)s")
    url, token = os.getenv("ORCH_SERVER_URL", ""), os.getenv("ORCH_NODE_TOKEN", "")
    if not url or not token:
        sys.exit("Chýba ORCH_SERVER_URL alebo ORCH_NODE_TOKEN (súbor ~/.config/orchestrator-node/env).")
    while True:
        try:
            url = check_lan_url(url)
            break
        except ValueError as e:
            sys.exit(str(e))
        except ConnectionError as e:
            if args.check:
                sys.exit(str(e))
            log.warning("%s – skúsim znova o 30 s", e)
            time.sleep(30)
    agent = Agent(Client(url, token))
    if args.check:
        try:
            resp = asyncio.run(agent.heartbeat())
        except ServerError as e:
            sys.exit(f"Server odmietol spojenie ({e.status}): {e}")
        except (OSError, ValueError) as e:
            sys.exit(f"Server {url} je nedostupný: {e}")
        claude = agent.claude.get("version") or "nenájdené (nastav ORCH_CLAUDE_BIN)"
        print(f"OK: uzol {resp.get('hostname', agent.name)} je zaregistrovaný na {url}. Claude Code: {claude}")
        return
    try:
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
