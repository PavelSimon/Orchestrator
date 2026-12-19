"""Nastavenia orchestrátora, ktoré sa dajú meniť z webu.

Poradie (vyhráva posledné):
  1. vstavané predvolené hodnoty,
  2. premenné prostredia / `.env` (viď `.env.example`),
  3. hodnoty uložené cez stránku Nastavenia (tabuľka `settings` v databáze).

Tajomstvá (API kľúče) sú v tabuľke `secrets`. API ich nikdy nevracia, len
informáciu, či sú nastavené. Databáza je mimo gitu (`*.db` v .gitignore,
odporúčaná cesta mimo repa cez ORCH_DB_URL).

Veci, ktoré si vyžadujú reštart (adresa, port, token, cesta k DB), sa menia
len v `.env` a stránka ich iba zobrazuje.
"""

from __future__ import annotations

import os
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import env_flag
from .models import Secret, Setting, now

ClaudeBackend = Literal["cli", "api", "off"]

# Názvy tajomstiev, ktoré sa dajú zadať z webu, a premenná prostredia ako záloha.
SECRETS: dict[str, str] = {
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "groq_api_key": "GROQ_API_KEY",
    "gemini_api_key": "GEMINI_API_KEY",
}


class OllamaHost(BaseModel):
    url: str
    # "auto" = všetky lokálne chatovacie modely na hoste, inak zoznam názvov.
    models: Literal["auto"] | list[str] = "auto"
    enabled: bool = True

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v.startswith(("http://", "https://")):
            raise ValueError("URL musí začínať http:// alebo https://")
        return v


class Settings(BaseModel):
    claude_backend: ClaudeBackend = "off"
    claude_model: str = "claude-opus-5-5"
    claude_timeout: int = Field(900, ge=10, le=7200)
    ollama_hosts: list[OllamaHost] = []
    ollama_allow_cloud: bool = False
    disabled_agents: list[str] = []
    max_parallel: int = Field(4, ge=1, le=64)
    max_attempts: int = Field(3, ge=1, le=10)

    @field_validator("ollama_hosts")
    @classmethod
    def _unique_hosts(cls, v: list[OllamaHost]) -> list[OllamaHost]:
        urls = [h.url for h in v]
        if len(urls) != len(set(urls)):
            raise ValueError("Ollama host je v zozname dvakrát")
        return v


class SettingsPatch(BaseModel):
    """Čiastočná zmena z webu – posielajú sa len menené kľúče."""

    claude_backend: ClaudeBackend | None = None
    claude_model: str | None = None
    claude_timeout: int | None = Field(None, ge=10, le=7200)
    ollama_hosts: list[OllamaHost] | None = None
    ollama_allow_cloud: bool | None = None
    disabled_agents: list[str] | None = None
    max_parallel: int | None = Field(None, ge=1, le=64)
    max_attempts: int | None = Field(None, ge=1, le=10)


def env_defaults() -> dict:
    """Hodnoty z prostredia / .env (bez tých, ktoré nie sú nastavené)."""
    from .agents import claude_backend

    out: dict = {}
    if os.getenv("ORCH_CLAUDE_BACKEND") or os.getenv("ANTHROPIC_API_KEY") or os.getenv("ORCH_USE_CLAUDE"):
        out["claude_backend"] = claude_backend() or "off"
    if os.getenv("ORCH_CLAUDE_MODEL"):
        out["claude_model"] = os.environ["ORCH_CLAUDE_MODEL"]
    if os.getenv("ORCH_CLAUDE_TIMEOUT"):
        out["claude_timeout"] = int(float(os.environ["ORCH_CLAUDE_TIMEOUT"]))
    url = os.getenv("ORCH_OLLAMA_URL")
    if url:
        raw = os.getenv("ORCH_OLLAMA_MODELS", "").strip()
        models: str | list[str] = "auto" if raw.lower() in {"", "auto"} else [m.strip() for m in raw.split(",") if m.strip()]
        out["ollama_hosts"] = [{"url": url, "models": models}]
    if os.getenv("ORCH_OLLAMA_ALLOW_CLOUD"):
        out["ollama_allow_cloud"] = env_flag("ORCH_OLLAMA_ALLOW_CLOUD")
    return out


def stored(s: Session) -> dict:
    return {row.key: row.value for row in s.scalars(select(Setting))}


def effective(s: Session) -> tuple[Settings, dict[str, str]]:
    """Platné nastavenia a odkiaľ ktorá hodnota pochádza (default / env / web)."""
    env, db = env_defaults(), stored(s)
    sources = {k: "default" for k in Settings.model_fields}
    sources.update({k: "env" for k in env if k in sources})
    sources.update({k: "web" for k in db if k in sources})
    merged = {**env, **{k: v for k, v in db.items() if k in Settings.model_fields}}
    return Settings.model_validate(merged), sources


def save(s: Session, patch: SettingsPatch) -> None:
    for key, value in patch.model_dump(exclude_unset=True, mode="json").items():
        if value is None:
            continue
        row = s.get(Setting, key)
        if row is None:
            s.add(Setting(key=key, value=value))
        else:
            row.value, row.updated_at = value, now()
    s.commit()


def reset(s: Session, key: str) -> bool:
    row = s.get(Setting, key)
    if row is None:
        return False
    s.delete(row)
    s.commit()
    return True


def get_secret(s: Session, name: str) -> str | None:
    row = s.get(Secret, name)
    if row and row.value:
        return row.value
    env = SECRETS.get(name)
    return os.getenv(env) if env else None


def secret_status(s: Session) -> dict[str, str | None]:
    """Pre každé tajomstvo: "web", "env" alebo None. Hodnota sa nevracia nikdy."""
    out: dict[str, str | None] = {}
    for name, env in SECRETS.items():
        row = s.get(Secret, name)
        out[name] = "web" if row and row.value else ("env" if os.getenv(env) else None)
    return out


def set_secret(s: Session, name: str, value: str) -> None:
    if name not in SECRETS:
        raise KeyError(name)
    row = s.get(Secret, name)
    value = value.strip()
    if not value:
        if row:
            s.delete(row)
    elif row is None:
        s.add(Secret(name=name, value=value))
    else:
        row.value, row.updated_at = value, now()
    s.commit()
