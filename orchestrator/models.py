"""Dátový model: Úloha (Task) -> Etapy (Stage) -> Tásky (Subtask)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel, Field


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _id() -> str:
    return uuid.uuid4().hex[:12]


class Status(str, Enum):
    PENDING = "pending"
    PLANNING = "planning"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


# --- Výstup plánovača (čo vráti Claude) ---------------------------------


class PlannedSubtask(BaseModel):
    title: str = Field(description="Krátky názov tásku")
    description: str = Field(description="Čo presne má agent urobiť")
    agent: str = Field(description="Názov agenta zo zoznamu dostupných agentov")


class PlannedStage(BaseModel):
    title: str = Field(description="Názov etapy")
    subtasks: list[PlannedSubtask]


class Plan(BaseModel):
    summary: str = Field(description="Jednovetové zhrnutie plánu")
    stages: list[PlannedStage]


# --- Runtime stav --------------------------------------------------------


class Subtask(BaseModel):
    id: str = Field(default_factory=_id)
    title: str
    description: str
    agent: str
    status: Status = Status.PENDING
    result: str | None = None
    error: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


class Stage(BaseModel):
    id: str = Field(default_factory=_id)
    title: str
    status: Status = Status.PENDING
    subtasks: list[Subtask] = Field(default_factory=list)


class Task(BaseModel):
    id: str = Field(default_factory=_id)
    prompt: str
    status: Status = Status.PENDING
    summary: str | None = None
    error: str | None = None
    stages: list[Stage] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None

    def apply_plan(self, plan: Plan) -> None:
        """Naplní úlohu etapami z plánu."""
        self.summary = plan.summary
        self.stages = [
            Stage(
                title=s.title,
                subtasks=[
                    Subtask(title=t.title, description=t.description, agent=t.agent)
                    for t in s.subtasks
                ],
            )
            for s in plan.stages
        ]


class TaskCreate(BaseModel):
    prompt: str = Field(min_length=1)
