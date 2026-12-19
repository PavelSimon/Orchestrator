"""Pydantic schémy: výstup plánovača a odpovede API."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, PrivateAttr


def _as_utc(v: datetime) -> datetime:
    # SQLite vracia časy bez zóny; ukladáme ich v UTC, tak im zónu doplníme,
    # aby ich prehliadač správne previedol na miestny čas.
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v


UtcDateTime = Annotated[datetime, AfterValidator(_as_utc)]

# --- Výstup plánovača (čo vráti Claude) ---------------------------------


class PlannedSubtask(BaseModel):
    title: str = Field(description="Krátky názov tásku")
    instructions: str = Field(description="Čo presne má agent urobiť")
    agent: str = Field(description="Názov agenta zo zoznamu dostupných agentov")
    required_capabilities: list[str] = Field(
        default_factory=list, description="Napr. code, long_context, fast, local_only"
    )


class PlannedStage(BaseModel):
    title: str = Field(description="Názov etapy")
    goal: str = Field(description="Čo má etapa dosiahnuť")
    subtasks: list[PlannedSubtask]


class Plan(BaseModel):
    title: str = Field(description="Krátky názov úlohy (do 60 znakov)")
    summary: str = Field(description="Jednovetové zhrnutie plánu")
    stages: list[PlannedStage]
    # Spotreba volania plánovača (nie je súčasťou JSON schémy pre model).
    _usage: dict | None = PrivateAttr(default=None)


# --- API -----------------------------------------------------------------


class TaskCreate(BaseModel):
    prompt: str = Field(min_length=1)
    priority: int = Field(default=5, ge=0, le=9)


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class NodeOut(_Out):
    id: str
    hostname: str
    os: str
    role: str
    gpu: dict | None
    runtimes: dict | None
    agent_version: str | None
    last_seen_at: UtcDateTime
    paired: bool = False  # má token Node agenta


class NodeEnroll(BaseModel):
    hostname: str = Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class NodeHeartbeat(BaseModel):
    hostname: str
    os: str
    role: str = "worker"
    gpu: dict | None = None
    runtimes: dict | None = None
    agent_version: str | None = None


class RunOut(_Out):
    id: str
    attempt: int
    agent: str
    model: str | None
    node_id: str | None
    status: str
    output_text: str | None
    usage: dict | None
    error: dict | None
    started_at: UtcDateTime | None
    finished_at: UtcDateTime | None


class SubtaskOut(_Out):
    id: str
    seq: int
    title: str
    instructions: str
    status: str
    required_capabilities: list[str]
    assigned_agent: str | None
    attempt_count: int
    max_attempts: int
    result: str | None
    runs: list[RunOut]


class StageOut(_Out):
    id: str
    seq: int
    title: str
    goal: str | None
    status: str
    subtasks: list[SubtaskOut]


class TaskOut(_Out):
    id: str
    title: str
    prompt: str
    status: str
    priority: int
    planner: str | None
    result_summary: str | None
    error: str | None
    created_at: UtcDateTime
    finished_at: UtcDateTime | None
    planner_usage: dict | None = None
    source: dict | None = None  # napr. relácia Claude Code (session_tasks.py)
    stages: list[StageOut]

