"""Pydantic schémy: výstup plánovača a odpovede API."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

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
    last_seen_at: datetime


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
    started_at: datetime | None
    finished_at: datetime | None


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
    created_at: datetime
    finished_at: datetime | None
    stages: list[StageOut]

