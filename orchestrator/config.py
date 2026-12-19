"""Konfigurácia z premenných prostredia a lokálneho súboru `.env`.

Všetko, čo je osobné (kľúče, adresy strojov, zoznam modelov, cesta k databáze),
patrí do `.env`, ktorý git ignoruje. V repe je len `.env.example`.

Poradie: premenné prostredia > `.env` (cesta z ORCH_ENV_FILE, inak `./.env`).
"""

from __future__ import annotations

import os
from pathlib import Path

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def load_env_file(path: str | os.PathLike | None = None) -> Path | None:
    """Načíta `KEY=VALUE` riadky do os.environ; existujúce premenné neprepisuje."""
    p = Path(path or os.getenv("ORCH_ENV_FILE") or ".env").expanduser()
    if not p.is_file():
        return None
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        os.environ.setdefault(key, value)
    return p


def env_flag(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in {"1", "true", "yes", "on"}


def api_token() -> str | None:
    return os.getenv("ORCH_API_TOKEN") or None


def is_loopback(host: str) -> bool:
    host = host.strip("[]").lower()
    return host in LOOPBACK or host.startswith("127.")
