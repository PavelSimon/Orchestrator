"""Pokračovania a nové relácie Claude Code ako úlohy (stránka Úlohy, Dashboard, Štatistiky).

Pokračovanie relácie (``claude -p --resume``) aj nová relácia na uzle bežia mimo
plánovača. Aby boli vidno medzi ostatnými úlohami, každé spustenie sa zapíše ako
Task s jednou etapou, jedným táskom a jedným pokusom (Run):

- stav, čas začiatku a konca, počítač (Run.node_id), odpoveď (Run.output_text),
- spotreba tokenov v rovnakom tvare ako ostatné volania claude CLI (Štatistiky),
- ``Task.source`` nesie odkaz na reláciu (uzol, ID relácie, priečinok).

Zdrojom je stav úlohy z ``claude_resume.Job.as_dict()`` – na serveri priamo
z ResumeManager, z uzlov z heartbeatu Node agenta. Zápis je idempotentný podľa
``Task.external_id``, takže opakovaný heartbeat nič nezdvojí.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from pathlib import PurePath

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from .models import Node, Run, RunStatus, Stage, StageStatus, Subtask, SubtaskStatus, Task, TaskStatus

log = logging.getLogger(__name__)

OUTPUT_LIMIT = 60_000
THROTTLE = 3.0  # s – priebežný výstup sa zapisuje najviac raz za toľko sekúnd

_STATUS = {
    "running": (TaskStatus.RUNNING, StageStatus.RUNNING, SubtaskStatus.RUNNING, RunStatus.RUNNING),
    "done": (TaskStatus.COMPLETED, StageStatus.COMPLETED, SubtaskStatus.SUCCEEDED, RunStatus.SUCCEEDED),
    "error": (TaskStatus.FAILED, StageStatus.FAILED, SubtaskStatus.FAILED, RunStatus.FAILED),
    "stopped": (TaskStatus.CANCELLED, StageStatus.CANCELLED, SubtaskStatus.CANCELLED, RunStatus.CANCELLED),
}


def _dt(ts: object) -> datetime | None:
    return datetime.fromtimestamp(ts, timezone.utc) if isinstance(ts, (int, float)) and ts > 0 else None


def _transcript(job: dict) -> str:
    """Odpoveď ako text: texty modelu a riadky s použitými nástrojmi."""
    lines = []
    for i in job.get("items") or []:
        if not isinstance(i, dict) or not isinstance(i.get("text"), str):
            continue
        lines.append(f"▸ {i['text']}" if i.get("type") == "tool" else i["text"])
    text = "\n\n".join(lines)
    return text if len(text) <= OUTPUT_LIMIT else "…" + text[-OUTPUT_LIMIT:]


def usage_of_job(job: dict) -> dict | None:
    """Spotreba v normalizovanom tvare (ako claude_cli.usage_of)."""
    u = job.get("usage") if isinstance(job.get("usage"), dict) else None
    mu = job.get("model_usage") if isinstance(job.get("model_usage"), dict) else {}
    if not u and job.get("cost_usd") is None:
        return None
    u = u or {}
    ctx = max((m.get("contextWindow") or 0 for m in mu.values() if isinstance(m, dict)), default=0) or None
    return {
        "input_tokens": u.get("input_tokens", 0),
        "output_tokens": u.get("output_tokens", 0),
        "cache_read_tokens": u.get("cache_read_input_tokens", 0),
        "cache_write_tokens": u.get("cache_creation_input_tokens", 0),
        "cost_usd": job.get("cost_usd"),
        "duration_ms": job.get("duration_ms"),
        "context_window": ctx,
        "models": list(mu) or None,
        "via": "claude-cli",
    }


class SessionTaskRecorder:
    def __init__(self, sessions: sessionmaker) -> None:
        self.sessions = sessions
        self._seen: dict[str, tuple] = {}  # external_id -> (stav, počet položiek, čas zápisu)

    @staticmethod
    def external_id(job: dict, node_id: str | None) -> str:
        return f"cc:{node_id or 'server'}:{job.get('id')}"

    def record(
        self, job: dict, node_id: str | None, hostname: str | None = None, session_title: str | None = None, local: bool = False
    ) -> str | None:
        """Zapíše alebo aktualizuje úlohu pre stav ``job``. Vráti id úlohy (alebo None)."""
        if not isinstance(job, dict) or not job.get("id") or job.get("status") not in _STATUS:
            return None
        ext = self.external_id(job, None if local else node_id)
        status = job["status"]
        n_items = len(job.get("items") or [])
        prev = self._seen.get(ext)
        if prev and prev[0] == status and (prev[1] == n_items or (status == "running" and time.time() - prev[2] < THROTTLE)):
            return None
        try:
            with self.sessions() as s:
                tid = self._upsert(s, ext, job, node_id, hostname, session_title, local)
                s.commit()
        except Exception:  # noqa: BLE001 – zápis úlohy nesmie zastaviť reláciu
            log.exception("Úlohu pre reláciu sa nepodarilo zapísať")
            return None
        self._seen[ext] = (status, n_items, time.time())
        return tid

    def _upsert(self, s, ext: str, job: dict, node_id, hostname, session_title, local) -> str:  # noqa: ANN001
        task_st, stage_st, sub_st, run_st = _STATUS[job["status"]]
        if not hostname and node_id:
            node = s.get(Node, node_id)
            hostname = node.hostname if node else None
        kind = job.get("kind") or "resume"
        prompt = str(job.get("prompt") or "")
        cwd = str(job.get("cwd") or "")
        project = PurePath(cwd).name if cwd else "?"
        started = _dt(job.get("started_at")) or datetime.now(timezone.utc)
        finished = _dt(job.get("finished_at"))
        task = s.scalar(select(Task).where(Task.external_id == ext))
        if task is None:
            first = prompt.strip().splitlines()[0] if prompt.strip() else "(bez zadania)"
            task = Task(
                title=first[:120],
                prompt=prompt,
                priority=5,
                planner="claude-session",
                external_id=ext,
                created_at=started,
            )
            stage = Stage(seq=1, title="Relácia Claude Code", goal=cwd or None)
            sub = Subtask(
                seq=1,
                title="Pokračovanie relácie" if kind == "resume" else "Nová relácia",
                instructions=prompt,
                assigned_agent="claude-code",
                max_attempts=1,
                attempt_count=1,
            )
            sub.runs.append(Run(attempt=1, agent="claude-code", node_id=node_id, started_at=started))
            stage.subtasks.append(sub)
            task.stages.append(stage)
            s.add(task)
        stage = task.stages[0]
        sub = stage.subtasks[0]
        run = sub.runs[-1]
        sid = job.get("result_session_id") or job.get("session_id") or None
        task.source = {
            "type": "claude_session",
            "kind": kind,
            "session_id": sid,
            "node_id": node_id,
            # kde je relácia na stránke Relácie: "server" alebo id uzla s Node agentom
            "node_ref": "server" if local else node_id,
            "hostname": hostname,
            "cwd": cwd or None,
            "project_name": project,
            "session_title": session_title or (task.source or {}).get("session_title"),
            "permission_mode": job.get("permission_mode"),
            "permission_denials": job.get("permission_denials") or [],
        }
        where = f" na {hostname}" if hostname else ""
        task.result_summary = f"{'Pokračovanie relácie' if kind == 'resume' else 'Nová relácia'} Claude Code · {project}{where}"
        task.status, stage.status, sub.status, run.status = task_st, stage_st, sub_st, run_st
        transcript = _transcript(job)
        result = job.get("result") if isinstance(job.get("result"), str) and job.get("result") else None
        run.output_text = transcript or result
        sub.result = result or transcript or None
        usage = usage_of_job(job)
        if usage:
            run.usage = usage
            run.model = (usage.get("models") or [None])[0]
        run.node_id = node_id or run.node_id
        error = job.get("error")
        if job["status"] == "error":
            msg = str(error or "neznáma chyba")[:2000]
            task.error = msg
            run.error = {"kind": "provider_error", "message": msg, "retryable": False}
        elif job["status"] == "stopped":
            task.error = "Zastavené z webu"
            run.error = {"kind": "cancelled", "message": "Zastavené z webu", "retryable": False}
        else:
            task.error, run.error = None, None
        if job["status"] != "running":
            task.finished_at = run.finished_at = finished or datetime.now(timezone.utc)
        else:  # napr. po reštarte servera uzol hlási, že úloha stále beží
            task.finished_at = run.finished_at = None
        s.flush()
        return task.id
