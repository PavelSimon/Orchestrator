"""Štatistiky spotreby: tokeny, cena, čas – podľa providera, modelu, dňa a úlohy.

Zdrojom sú `Run.usage` (každý pokus agenta) a `Task.planner_usage` (volanie
plánovača). Normalizované kľúče usage:
  input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
  cost_usd (pri predplatnom je to API ekvivalent, nie skutočná platba),
  duration_ms, context_window, models, via (claude-cli / claude-api / ollama / mock)
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import claude_cli
from .models import Run, Stage, Subtask, Task

TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
PROVIDER_LABEL = {
    "claude-cli": "Claude (predplatné)",
    "claude-api": "Claude API",
    "ollama": "Ollama (lokálne)",
    "codex-cli": "Codex (predplatné)",
    "mock": "Testovací",
}


def _utc(d: datetime | None) -> datetime | None:
    return d.replace(tzinfo=timezone.utc) if d and d.tzinfo is None else d


def provider_of(usage: dict | None, agent: str = "") -> str:
    via = (usage or {}).get("via")
    if via:
        return via
    if agent.startswith("ollama:"):
        return "ollama"
    if agent.startswith("mock"):
        return "mock"
    if agent == "codex":
        return "codex-cli"
    return "claude-cli" if agent == "claude" or agent.startswith("claude:") else "unknown"


def tokens(usage: dict | None) -> int:
    u = usage or {}
    return sum(int(u.get(k) or 0) for k in TOKEN_KEYS)


def _empty() -> dict:
    return {"calls": 0, "failed": 0, **{k: 0 for k in TOKEN_KEYS}, "tokens": 0, "cost_usd": 0.0, "duration_ms": 0}


def _add(acc: dict, usage: dict | None, failed: bool = False) -> None:
    u = usage or {}
    acc["calls"] += 1
    acc["failed"] += int(failed)
    for k in TOKEN_KEYS:
        acc[k] += int(u.get(k) or 0)
    acc["tokens"] += tokens(u)
    acc["cost_usd"] += float(u.get("cost_usd") or 0)
    acc["duration_ms"] += int(u.get("duration_ms") or 0)


def compute(s: Session, days: int | None = 30, tz_offset_min: int = 0, now: datetime | None = None) -> dict:
    """tz_offset_min = posun miestneho času voči UTC v minútach (pre zoskupenie po dňoch)."""
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days) if days else None
    local = timedelta(minutes=tz_offset_min)

    q = (
        select(Run, Task.id, Task.title, Task.status, Task.created_at)
        .join(Subtask, Run.subtask_id == Subtask.id)
        .join(Stage, Subtask.stage_id == Stage.id)
        .join(Task, Stage.task_id == Task.id)
    )
    tq = select(Task)
    if since is not None:
        q = q.where(Run.created_at >= since)
        tq = tq.where(Task.created_at >= since)

    # Jedno "volanie" = (provider, model, usage, čas, úloha, zlyhalo?)
    calls: list[tuple[str, str, dict | None, datetime, str, bool]] = []
    task_meta: dict[str, dict] = {}
    rate_limited: list[dict] = []
    for run, tid, title, status, tcreated in s.execute(q):
        at = _utc(run.started_at or run.created_at)
        failed = run.error is not None
        calls.append((provider_of(run.usage, run.agent), run.model or run.agent, run.usage, at, tid, failed))
        task_meta.setdefault(tid, {"id": tid, "title": title, "status": status, "created_at": _utc(tcreated)})
        if run.error and run.error.get("kind") == "rate_limited":
            rate_limited.append({"at": at, "agent": run.agent, "message": str(run.error.get("message", ""))[:300]})
    for task in s.scalars(tq):
        task_meta.setdefault(
            task.id, {"id": task.id, "title": task.title, "status": task.status, "created_at": _utc(task.created_at)}
        )
        if task.planner_usage:
            u = task.planner_usage
            model = (u.get("models") or [task.planner or "plánovač"])[0]
            calls.append((provider_of(u), model, u, _utc(task.created_at), task.id, False))

    totals = _empty()
    by_model: dict[tuple[str, str], dict] = defaultdict(_empty)
    by_provider: dict[str, dict] = defaultdict(_empty)
    by_day: dict[str, dict] = defaultdict(lambda: {"tokens": 0, "cost_usd": 0.0, "calls": 0, "by_provider": defaultdict(int)})
    by_task: dict[str, dict] = defaultdict(_empty)
    for prov, model, usage, at, tid, failed in calls:
        _add(totals, usage, failed)
        _add(by_model[(prov, model)], usage, failed)
        _add(by_provider[prov], usage, failed)
        _add(by_task[tid], usage, failed)
        day = (at + local).date().isoformat() if at else "?"
        d = by_day[day]
        d["tokens"] += tokens(usage)
        d["cost_usd"] += float((usage or {}).get("cost_usd") or 0)
        d["calls"] += 1
        d["by_provider"][prov] += tokens(usage)

    def share(n: int) -> float:
        return round(100 * n / totals["tokens"], 1) if totals["tokens"] else 0.0

    totals["tasks"] = len(task_meta)
    return {
        "since": since,
        "days": days,
        "totals": totals,
        "by_provider": sorted(
            ({"provider": p, "label": PROVIDER_LABEL.get(p, p), **v, "share": share(v["tokens"])} for p, v in by_provider.items()),
            key=lambda r: -r["tokens"],
        ),
        "by_model": sorted(
            (
                {"provider": p, "label": PROVIDER_LABEL.get(p, p), "model": m, **v, "share": share(v["tokens"])}
                for (p, m), v in by_model.items()
            ),
            key=lambda r: -r["tokens"],
        ),
        "by_day": [{"day": k, **{**v, "by_provider": dict(v["by_provider"])}} for k, v in sorted(by_day.items())],
        "tasks": sorted(
            ({**task_meta[t], **v} for t, v in by_task.items() if t in task_meta), key=lambda r: -r["tokens"]
        )[:20],
        "limits": {
            "claude": dict(claude_cli.RATE_LIMITS),
            "rate_limited_recent": sorted(rate_limited, key=lambda r: r["at"] or now, reverse=True)[:10],
        },
    }
