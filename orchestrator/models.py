"""Doménový model podľa docs/data-model.md (podmnožina pre MVP).

Task (úloha) ─< Stage (etapa) ─< Subtask (tásk) ─< Run (pokus) ─< RunEvent
Node (stroj v LAN)

Zatiaľ chýba: Agent/Provider/ModelProfile v DB (agenti sú v kóde), Artifact,
fronty (queue_items), závislosti táskov v etape, schvaľovanie plánu.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    # GUESS: data-model.md navrhuje ULID; v MVP stačí uuid4 bez ďalšej závislosti.
    return uuid.uuid4().hex


class TaskStatus(str, Enum):
    DRAFT = "draft"
    PLANNING = "planning"
    AWAITING_APPROVAL = "awaiting_approval"  # zatiaľ nepoužité (plan_approval=auto)
    RUNNING = "running"
    PAUSED = "paused"  # zatiaľ nepoužité
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"  # zatiaľ nepoužité


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class SubtaskStatus(str, Enum):
    PENDING = "pending"
    BLOCKED = "blocked"
    READY = "ready"
    QUEUED = "queued"
    RUNNING = "running"
    NEEDS_REVIEW = "needs_review"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class RunStatus(str, Enum):
    STARTING = "starting"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class _Common:
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class Node(_Common, Base):
    __tablename__ = "nodes"

    hostname: Mapped[str] = mapped_column(String(255), unique=True)
    os: Mapped[str] = mapped_column(String(32))  # macos / windows / linux / android
    role: Mapped[str] = mapped_column(String(16), default="worker")  # server / worker / client
    gpu: Mapped[dict | None] = mapped_column(JSON, default=None)
    runtimes: Mapped[dict | None] = mapped_column(JSON, default=None)  # napr. {"ollama": {"url":..., "models": [...]}}
    agent_version: Mapped[str | None] = mapped_column(String(32), default=None)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    # SHA-256 tokenu Node agenta (samotný token server neukladá); None = agent nie je spárovaný
    token_hash: Mapped[str | None] = mapped_column(String(64), default=None, index=True)


class Task(_Common, Base):
    __tablename__ = "tasks"

    title: Mapped[str] = mapped_column(String(255))
    prompt: Mapped[str] = mapped_column(Text)
    status: Mapped[TaskStatus] = mapped_column(String(32), default=TaskStatus.DRAFT)
    priority: Mapped[int] = mapped_column(Integer, default=5)
    planner: Mapped[str | None] = mapped_column(String(64), default=None)
    planner_usage: Mapped[dict | None] = mapped_column(JSON, default=None)  # spotreba plánovača
    result_summary: Mapped[str | None] = mapped_column(Text, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # Úlohy mimo plánovača (pokračovanie relácie Claude Code): kľúč zdroja a odkaz naň.
    external_id: Mapped[str | None] = mapped_column(String(64), default=None, index=True)
    source: Mapped[dict | None] = mapped_column(JSON, default=None)

    stages: Mapped[list[Stage]] = relationship(
        back_populates="task", order_by="Stage.seq", cascade="all, delete-orphan", lazy="selectin"
    )


class Stage(_Common, Base):
    __tablename__ = "stages"

    task_id: Mapped[str] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(255))
    goal: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[StageStatus] = mapped_column(String(32), default=StageStatus.PENDING)

    task: Mapped[Task] = relationship(back_populates="stages")
    subtasks: Mapped[list[Subtask]] = relationship(
        back_populates="stage", order_by="Subtask.seq", cascade="all, delete-orphan", lazy="selectin"
    )


class Subtask(_Common, Base):
    __tablename__ = "subtasks"

    stage_id: Mapped[str] = mapped_column(ForeignKey("stages.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    title: Mapped[str] = mapped_column(String(255))
    instructions: Mapped[str] = mapped_column(Text)
    status: Mapped[SubtaskStatus] = mapped_column(String(32), default=SubtaskStatus.PENDING)
    required_capabilities: Mapped[list] = mapped_column(JSON, default=list)
    assigned_agent: Mapped[str | None] = mapped_column(String(128), default=None)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0)
    result: Mapped[str | None] = mapped_column(Text, default=None)

    stage: Mapped[Stage] = relationship(back_populates="subtasks")
    runs: Mapped[list[Run]] = relationship(
        back_populates="subtask", order_by="Run.attempt", cascade="all, delete-orphan", lazy="selectin"
    )


class Run(_Common, Base):
    __tablename__ = "runs"

    subtask_id: Mapped[str] = mapped_column(ForeignKey("subtasks.id", ondelete="CASCADE"), index=True)
    attempt: Mapped[int] = mapped_column(Integer)
    agent: Mapped[str] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(128), default=None)
    node_id: Mapped[str | None] = mapped_column(ForeignKey("nodes.id"), default=None)
    status: Mapped[RunStatus] = mapped_column(String(32), default=RunStatus.STARTING)
    output_text: Mapped[str | None] = mapped_column(Text, default=None)
    usage: Mapped[dict | None] = mapped_column(JSON, default=None)
    error: Mapped[dict | None] = mapped_column(JSON, default=None)  # {kind, message, retryable}
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)

    subtask: Mapped[Subtask] = relationship(back_populates="runs")
    node: Mapped[Node | None] = relationship(lazy="selectin")


class RunEvent(Base):
    """Append-only log udalostí behu (status, log, error, text)."""

    __tablename__ = "run_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Conversation(_Common, Base):
    """Trvalá konverzácia: Claude ako orchestrátor si pamätá priebeh (relácia claude CLI)."""

    __tablename__ = "conversations"

    title: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(16), default="idle")  # idle / busy
    model: Mapped[str | None] = mapped_column(String(128), default=None)  # None = podľa nastavení
    # Relácia `claude` orchestrátora (--session-id / --resume) a jej stály priečinok.
    orch_session_id: Mapped[str | None] = mapped_column(String(64), default=None)
    orch_session_ready: Mapped[bool | None] = mapped_column(default=False)
    workdir: Mapped[str | None] = mapped_column(Text, default=None)
    # Výsledky delegovaných táskov, ktoré orchestrátor ešte nevidel (pri vypnutom zhrnutí).
    pending_context: Mapped[str | None] = mapped_column(Text, default=None)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    archived: Mapped[bool | None] = mapped_column(default=False)
    # Konverzácia naviazaná na reláciu Claude Code (stránka Relácie): orchestrátorom je
    # samotná relácia, pokračuje sa v nej cez `claude -p --resume` v jej priečinku.
    cc_node: Mapped[str | None] = mapped_column(String(64), default=None)  # "server" alebo id uzla
    cc_session_id: Mapped[str | None] = mapped_column(String(128), default=None, index=True)
    cc_cwd: Mapped[str | None] = mapped_column(Text, default=None)
    permission_mode: Mapped[str | None] = mapped_column(String(32), default=None)

    messages: Mapped[list[ConversationMessage]] = relationship(
        back_populates="conversation", order_by="ConversationMessage.seq", cascade="all, delete-orphan"
    )


class ConversationMessage(Base):
    """Správa konverzácie. role: user / assistant / route (rozhodnutie orchestrátora) /
    delegation (výsledky delegovaných táskov) / system (napr. prerušenie) / error."""

    __tablename__ = "conversation_messages"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[dict | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class Setting(Base):
    """Nastavenie zmenené z webu (prekrýva hodnotu z .env). Viď settings.py."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict | list | str | int | bool | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Secret(Base):
    """API kľúč zadaný z webu. Cez API sa nikdy nevracia."""

    __tablename__ = "secrets"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
