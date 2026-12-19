"""Pokračovanie neaktívnej relácie Claude Code z webu.

Webová stránka Relácie pošle nové zadanie do existujúcej relácie. Server spustí
**oficiálne, nemodifikované** ``claude -p --resume <id>`` v priečinku projektu tej
relácie, zadanie mu dá cez stdin a priebeh číta z ``--output-format stream-json``.
Claude Code si históriu načíta sám a odpoveď dopíše do toho istého JSONL súboru,
takže reláciu potom možno otvoriť aj v termináli či v appke (``claude --resume``).

Bezpečnosť a súbežnosť:

- pokračovať sa dá len v relácii, ktorej proces ``claude`` nebeží (register
  ``~/.claude/sessions``) – dva procesy by do jedného súboru zapisovali naraz;
- naraz beží najviac jedno pokračovanie na reláciu a ``MAX_JOBS`` spolu;
- nástroje sa riadia používateľovými nastaveniami Claude Code (povolenia v
  ``settings.json``); v ``-p`` režime sa nikto nepýta, takže nepovolené nástroje
  sa odmietnu a vypíšu sa ako odmietnuté. Voliteľne ``acceptEdits`` (úpravy súborov
  bez pýtania). Režim bez povolení (bypass) sa z webu ponúkať nebude;
- proces dostane minimálne prostredie ako ostatné volania CLI (claude_cli.cli_env).

Stav úloh je len v pamäti servera. Formát stream-json je overený na volaniach
plánovača; udalosti ``assistant``/``user`` s blokmi tool_use/tool_result sú GUESS
podľa dokumentácie Agent SDK.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import claude_sessions as cs
from .claude_cli import claude_bin, cli_env
from .config import env_flag

PERMISSION_MODES = ("default", "acceptEdits")
MAX_JOBS = 3
MAX_PROMPT = 100_000
_SID_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z_-]{7,127}$")
TEXT_LIMIT = 20_000  # na položku výstupu
HISTORY_TEXT = 4_000


class ResumeError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def enabled() -> bool:
    return cs.enabled() and env_flag("ORCH_CLAUDE_RESUME", True)


def timeout() -> float:
    try:
        return max(30.0, float(os.getenv("ORCH_CLAUDE_RESUME_TIMEOUT", "3600")))
    except ValueError:
        return 3600.0


def session_file(sid: str, root: Path | None = None) -> Path | None:
    if not _SID_RE.match(sid):
        return None
    root = root or cs.projects_dir()
    for f in root.glob(f"*/{sid}.jsonl"):
        return f
    return None


def _lines(path: Path):
    with path.open("rb") as fh:
        for raw in fh:
            try:
                d = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(d, dict):
                yield d


def session_cwd(path: Path) -> str | None:
    cwd = None
    for d in _lines(path):
        if isinstance(d.get("cwd"), str) and d["cwd"]:
            cwd = d["cwd"]
    return cwd


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _tool_summary(name: str, inp: object) -> str:
    """Krátky popis volania nástroja (príkaz, súbor, vzor) bez celého vstupu."""
    if not isinstance(inp, dict):
        return name
    for k in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt"):
        v = inp.get(k)
        if isinstance(v, str) and v:
            return f"{name}: {_cut(' '.join(v.split()), 160)}"
    return name


def history(sid: str, limit: int = 40, root: Path | None = None) -> dict:
    """Posledné správy relácie: zadania človeka a texty odpovedí (bez výsledkov nástrojov)."""
    path = session_file(sid, root)
    if path is None:
        raise ResumeError(404, "Relácia sa nenašla")
    items: list[dict] = []
    by_id: dict[str, dict] = {}
    for d in _lines(path):
        t = d.get("type")
        msg = d.get("message")
        if t not in ("user", "assistant") or not isinstance(msg, dict) or d.get("isSidechain"):
            continue
        at = d.get("timestamp")
        if t == "user":
            if d.get("isMeta") or d.get("isCompactSummary"):
                continue
            text = cs._prompt_text(msg)
            if text:
                items.append({"role": "user", "text": _cut(text, HISTORY_TEXT), "at": at})
            continue
        mid = msg.get("id") or d.get("uuid") or ""
        item = by_id.get(mid)
        if item is None:
            item = {"role": "assistant", "text": "", "tools": [], "at": at}
            by_id[mid] = item
            items.append(item)
        content = msg.get("content")
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text" and isinstance(b.get("text"), str):
                item["text"] = (item["text"] + "\n\n" + b["text"]).strip()
            elif b.get("type") == "tool_use":
                item["tools"].append(_tool_summary(str(b.get("name") or "?"), b.get("input")))
    items = [i for i in items if i["role"] == "user" or i["text"] or i["tools"]]
    for i in items:
        if i["role"] == "assistant":
            i["text"] = _cut(i["text"], HISTORY_TEXT)
            i["tools"] = i["tools"][:30]
    return {"session_id": sid, "total": len(items), "messages": items[-max(1, limit) :]}


@dataclass
class Job:
    session_id: str
    prompt: str
    permission_mode: str
    cwd: str
    kind: str = "resume"  # resume | new (nová relácia v zvolenom priečinku)
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "running"  # running | done | error | stopped
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    items: list[dict] = field(default_factory=list)
    result: str | None = None
    error: str | None = None
    cost_usd: float | None = None
    usage: dict | None = None
    permission_denials: list[str] = field(default_factory=list)
    result_session_id: str | None = None
    model_usage: dict | None = None
    duration_ms: int | None = None
    # Štruktúrovaný výstup (konverzácie: rozhodnutie orchestrátora), JSON schéma ako text.
    json_schema: str | None = None
    structured_output: object = None
    proc: asyncio.subprocess.Process | None = None
    task: asyncio.Task | None = None

    @property
    def key(self) -> str:
        """Kľúč v ResumeManager.jobs: ID relácie, pri novej relácii ``new-<id úlohy>``."""
        return self.session_id if self.kind == "resume" else f"new-{self.id}"

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "key": self.key,
            "kind": self.kind,
            "session_id": self.session_id,
            "prompt": _cut(self.prompt, HISTORY_TEXT),
            "permission_mode": self.permission_mode,
            "cwd": self.cwd,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "items": self.items,
            "result": self.result,
            "error": self.error,
            "cost_usd": self.cost_usd,
            "usage": self.usage,
            "permission_denials": self.permission_denials,
            "result_session_id": self.result_session_id,
            "model_usage": self.model_usage,
            "duration_ms": self.duration_ms,
            "structured_output": self.structured_output,
        }

    def feed(self, ev: dict) -> None:
        t = ev.get("type")
        msg = ev.get("message")
        if t == "system" and ev.get("subtype") == "init" and isinstance(ev.get("session_id"), str):
            self.result_session_id = ev["session_id"]
        elif t == "assistant" and isinstance(msg, dict) and not ev.get("parent_tool_use_id"):
            content = msg.get("content")
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip():
                    self.items.append({"type": "text", "text": _cut(b["text"], TEXT_LIMIT)})
                elif b.get("type") == "tool_use":
                    self.items.append({"type": "tool", "text": _tool_summary(str(b.get("name") or "?"), b.get("input"))})
        elif t == "result":
            self.result = ev.get("result") if isinstance(ev.get("result"), str) else None
            self.cost_usd = ev.get("total_cost_usd")
            self.usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else None
            self.model_usage = ev.get("modelUsage") if isinstance(ev.get("modelUsage"), dict) else None
            self.duration_ms = ev.get("duration_ms") if isinstance(ev.get("duration_ms"), int) else None
            self.result_session_id = ev.get("session_id") or self.result_session_id
            self.structured_output = ev.get("structured_output")
            for p in ev.get("permission_denials") or []:
                if isinstance(p, dict):
                    self.permission_denials.append(_tool_summary(str(p.get("tool_name") or "?"), p.get("tool_input")))
            if ev.get("is_error"):
                self.error = str(self.result or ev.get("subtype") or "neznáma chyba")[:2000]


def build_cmd(sid: str | None, permission_mode: str, json_schema: str | None = None) -> list[str]:
    """``sid`` None = nová relácia v priečinku procesu."""
    return [
        claude_bin(), "-p",
        *(["--resume", sid] if sid else []),
        "--output-format", "stream-json", "--verbose",
        "--permission-mode", permission_mode,
        *(["--json-schema", json_schema] if json_schema else []),
    ]  # fmt: skip


def _schema_text(json_schema: object) -> str | None:
    """Schéma ako JSON text (príde ako dict zo servera alebo text); zlá schéma sa ignoruje."""
    if not json_schema:
        return None
    if isinstance(json_schema, str):
        try:
            json_schema = json.loads(json_schema)
        except ValueError:
            return None
    if not isinstance(json_schema, dict) or len(json.dumps(json_schema)) > 50_000:
        return None
    return json.dumps(json_schema, ensure_ascii=False)


def _within(path: Path, roots: list[Path]) -> bool:
    return any(path == r or path.is_relative_to(r) for r in roots)


MAX_NEW_JOBS = 20  # koľko dokončených nových relácií si pamätať


def annotate_sessions(data: dict, resumer: "ResumeManager") -> dict:
    """Doplní do zoznamu relácií stav pokračovaní a či sa dá pokračovať (server aj Node agent)."""
    can = enabled()
    data["resume_enabled"] = can
    for s in data.get("sessions", []):
        job = resumer.get(s["id"])
        s["resume_status"] = job.status if job else None
        busy = resumer.busy(s["id"])
        if busy:
            s["state"] = "active"
        s["resumable"] = can and not busy and not s["process_running"] and s["state"] == "idle"
    return data


class ResumeManager:
    """Pokračovania bežiace na pozadí; posledná úloha každej relácie ostáva v pamäti."""

    def __init__(self, root: Path | None = None, on_change=None) -> None:
        self._root = root
        self.jobs: dict[str, Job] = {}
        # Volá sa so stavom úlohy pri štarte, pri novom výstupe a na konci
        # (server ho používa na zápis do Úloh). Chyba v ňom úlohu nezastaví.
        self.on_change = on_change

    def _notify(self, job: Job) -> None:
        if self.on_change:
            try:
                self.on_change(job.as_dict())
            except Exception:  # noqa: BLE001
                logging.getLogger(__name__).exception("on_change zlyhal")

    def get(self, sid: str) -> Job | None:
        return self.jobs.get(sid)

    def running(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.status == "running" or j.proc is not None]

    def busy(self, sid: str) -> bool:
        j = self.jobs.get(sid)
        return bool(j and (j.status == "running" or j.proc is not None))

    @staticmethod
    def _check(prompt: str, permission_mode: str) -> str:
        if not enabled():
            raise ResumeError(403, "Pokračovanie relácií z webu je vypnuté (ORCH_CLAUDE_RESUME=0)")
        prompt = (prompt or "").strip()
        if not prompt:
            raise ResumeError(400, "Zadanie je prázdne")
        if len(prompt) > MAX_PROMPT:
            raise ResumeError(400, "Zadanie je príliš dlhé")
        if permission_mode not in PERMISSION_MODES:
            raise ResumeError(400, "Nepovolený režim povolení")
        return prompt

    def start_new(self, cwd: str, prompt: str, permission_mode: str, roots: list[Path], json_schema: object = None) -> Job:
        """Nová relácia ``claude -p`` v priečinku ``cwd``, ktorý musí ležať v ``roots``."""
        prompt = self._check(prompt, permission_mode)
        if not roots:
            raise ResumeError(403, "Nové relácie nie sú povolené (žiadne povolené priečinky)")
        try:
            path = Path(cwd).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as e:
            raise ResumeError(404, f"Priečinok neexistuje: {cwd}") from e
        if not path.is_dir():
            raise ResumeError(404, f"Nie je to priečinok: {cwd}")
        if not _within(path, [r.expanduser().resolve() for r in roots]):
            raise ResumeError(403, "Priečinok nie je medzi povolenými priečinkami tohto počítača")
        if len(self.running()) >= MAX_JOBS:
            raise ResumeError(429, f"Naraz môžu bežať najviac {MAX_JOBS} úlohy")
        job = Job(session_id="", prompt=prompt, permission_mode=permission_mode, cwd=str(path), kind="new",
                  json_schema=_schema_text(json_schema))  # fmt: skip
        done = [j for j in self.new_jobs() if j.status != "running" and j.proc is None]
        for old in sorted(done, key=lambda j: j.started_at)[: max(0, len(done) - MAX_NEW_JOBS + 1)]:
            self.jobs.pop(old.key, None)
        self.jobs[job.key] = job
        self._notify(job)
        job.task = asyncio.create_task(self._run(job))
        return job

    def start(self, sid: str, prompt: str, permission_mode: str = "default", json_schema: object = None) -> Job:
        prompt = self._check(prompt, permission_mode)
        path = session_file(sid, self._root)
        if path is None:
            raise ResumeError(404, "Relácia sa nenašla")
        if self.busy(sid):
            raise ResumeError(409, "V tejto relácii už pokračovanie beží")
        if sid in cs.running_sessions():
            raise ResumeError(409, "Relácia je otvorená v inom procese Claude Code. Zavri ju tam a skús znova.")
        if len(self.running()) >= MAX_JOBS:
            raise ResumeError(429, f"Naraz môžu bežať najviac {MAX_JOBS} pokračovania")
        cwd = session_cwd(path)
        if not cwd or not Path(cwd).is_dir():
            raise ResumeError(409, f"Priečinok projektu relácie neexistuje: {cwd or '?'}")
        job = Job(session_id=sid, prompt=prompt, permission_mode=permission_mode, cwd=cwd, json_schema=_schema_text(json_schema))
        self.jobs[sid] = job
        self._notify(job)
        job.task = asyncio.create_task(self._run(job))
        return job

    def new_jobs(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.kind == "new"]

    async def stop(self, sid: str) -> Job:
        job = self.jobs.get(sid)
        if not job or job.status != "running":
            raise ResumeError(409, "Nič nebeží")
        job.status = "stopped"
        if job.proc and job.proc.returncode is None:
            job.proc.terminate()
        return job

    async def _run(self, job: Job) -> None:
        try:
            job.proc = await asyncio.create_subprocess_exec(
                *build_cmd(job.session_id or None, job.permission_mode, job.json_schema),
                cwd=job.cwd,
                env=cli_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=32 * 1024 * 1024,
            )
        except (FileNotFoundError, PermissionError, NotADirectoryError) as e:
            self._finish(job, error=f"`claude` CLI sa nepodarilo spustiť ({e}). Nastav ORCH_CLAUDE_BIN.")
            return
        proc = job.proc
        assert proc.stdin and proc.stdout and proc.stderr
        proc.stdin.write(job.prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        err_task = asyncio.create_task(proc.stderr.read())
        try:
            async with asyncio.timeout(timeout()):
                while line := await proc.stdout.readline():
                    line = line.strip()
                    if not line.startswith(b"{"):
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        n = len(job.items)
                        job.feed(ev)
                        if len(job.items) != n:
                            self._notify(job)
                await proc.wait()
        except TimeoutError:
            proc.kill()
            await proc.wait()
            self._finish(job, error=f"claude neskončilo do {timeout():.0f} s, proces bol ukončený")
            return
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
            raise
        err = (await err_task).decode(errors="replace").strip()
        if job.status == "stopped":
            self._finish(job, status="stopped")
        elif job.error:
            self._finish(job, error=job.error)
        elif proc.returncode != 0 and job.result is None:
            self._finish(job, error=(err or f"claude skončilo s kódom {proc.returncode}")[:2000])
        else:
            self._finish(job, status="done")

    def _finish(self, job: Job, status: str = "error", error: str | None = None) -> None:
        job.status = "error" if error else status
        job.error = error
        job.finished_at = time.time()
        job.proc = None
        self._notify(job)

    async def shutdown(self) -> None:
        for j in self.running():
            if j.proc and j.proc.returncode is None:
                j.proc.terminate()
