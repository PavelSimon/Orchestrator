"""Prehľad relácií Claude Code na tomto serveri (len na čítanie).

Claude Code ukladá každú reláciu ako JSONL súbor:
``~/.claude/projects/<zakódovaný-priečinok>/<session-id>.jsonl``. Tento modul tie
súbory iba číta a vytiahne z nich krátky prehľad: priečinok projektu, názov alebo
prvé zadanie, poslednú aktivitu, či relácia práve beží a spotrebu tokenov.

Súkromie: nič sa nikam neposiela ani neukladá, výsledok ide len do API tohto
servera (chráneného tokenom). Texty zadaní sa skracujú. Cesta je nastaviteľná
(ORCH_CLAUDE_PROJECTS_DIR, inak CLAUDE_CONFIG_DIR/projects, inak ~/.claude/projects)
a funkcia sa dá vypnúť cez ORCH_CLAUDE_SESSIONS=0.

Formát JSONL nie je verejne zdokumentovaný, preto je čítanie zhovievavé:
neznáme riadky sa preskočia. Miesta, kde formát odhadujeme, sú označené GUESS.
"""

from __future__ import annotations

import html
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import env_flag

PREVIEW_CHARS = 200
# Záložné pravidlo, keď register procesov nehlási stav: relácia, do ktorej súboru
# sa zapisovalo za posledných N sekúnd, je "aktívna".
DEFAULT_ACTIVE_SECONDS = 120

# Zadania, ktoré nie sú od človeka (výstupy lokálnych príkazov, systémové vsuvky).
_NOISE_PREFIXES = (
    "<command-name>",
    "<command-message>",
    "<local-command-stdout>",
    "<local-command-stderr>",
    "<bash-input>",
    "<bash-stdout>",
    "Caveat:",
    "[Request interrupted",
)


# Obaly, ktoré do zadania vkladajú nadstavby (vzdialené relácie, IDE, hooky). Celý blok
# sa zahodí; zvyšné značky sa len odstránia a ich text ostane.
_DROP_BLOCKS = (
    "system-reminder", "system-note", "session-context", "project-memory", "user_memory",
    "local-command-caveat", "ide_opened_file", "ide_selection", "ide_diagnostics",
    "user-prompt-submit-hook", "env",
)  # fmt: skip
_DROP_RE = re.compile(
    r"<(" + "|".join(map(re.escape, _DROP_BLOCKS)) + r")\b[^>]*>.*?</\1\b[^>]*>", re.S
)
# Správa človeka zabalená v udalosti, napr. <message trigger="true" ...>text</message>.
_MESSAGE_RE = re.compile(r"<message\b([^>]*)>(.*?)</message>", re.S)
_CLOSE_RE = re.compile(r"</([A-Za-z][\w:-]*)\s*>")


def clean_prompt(text: str) -> str:
    """Odstráni z textu zadania interné obaly a nechá to, čo napísal človek."""
    if "<" not in text:
        return text.strip()
    original = text
    msgs = _MESSAGE_RE.findall(text)
    if msgs:
        human = [m for m in msgs if 'trust="principal"' in m[0] or 'from="human"' in m[0]]
        trig = [m for m in human or msgs if 'trigger="true"' in m[0]]
        text = (trig or human or msgs)[-1][1]
    text = _DROP_RE.sub(" ", text)
    # len párové značky (s uzatváracou), aby ostalo napr. „zmeň <div> na span“
    names = set(_CLOSE_RE.findall(text))
    if names:
        alt = "|".join(map(re.escape, names))
        text = re.sub(r"</?(?:" + alt + r")(?:\s[^<>]*)?/?>", " ", text)
    if text != original:  # obaly z udalostí majú text escapovaný ako HTML
        text = html.unescape(text)
    return text.strip()


def enabled() -> bool:
    return env_flag("ORCH_CLAUDE_SESSIONS", True)


def projects_dir() -> Path:
    if p := os.getenv("ORCH_CLAUDE_PROJECTS_DIR"):
        return Path(p).expanduser()
    base = os.getenv("CLAUDE_CONFIG_DIR") or "~/.claude"
    return Path(base).expanduser() / "projects"


def sessions_registry_dir() -> Path:
    """Register bežiacich procesov ``~/.claude/sessions/<pid>.json``.

    Overené na Claude Code 2.1.3xx (12/2026): kľúče pid, sessionId, cwd, name,
    status ("busy" počas práce, "idle" keď čaká), statusUpdatedAt, kind,
    entrypoint. Ak súbor alebo status chýba, rozhoduje čas posledného zápisu."""
    if p := os.getenv("ORCH_CLAUDE_SESSIONS_DIR"):
        return Path(p).expanduser()
    return projects_dir().parent / "sessions"


def active_seconds() -> int:
    try:
        return max(5, int(os.getenv("ORCH_CLAUDE_ACTIVE_SECONDS", DEFAULT_ACTIVE_SECONDS)))
    except ValueError:
        return DEFAULT_ACTIVE_SECONDS


def _short(text: str, n: int = PREVIEW_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _prompt_text(message: dict) -> str | None:
    """Text, ktorý napísal človek; None pre výsledky nástrojov a systémové vsuvky."""
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if not parts:  # napr. len tool_result
            return None
        text = "\n".join(parts)
    else:
        return None
    text = text.strip()
    if not text or text.startswith(_NOISE_PREFIXES):
        return None
    return clean_prompt(text) or None


@dataclass
class _Usage:
    input: int = 0
    output: int = 0
    cache_creation: int = 0
    cache_read: int = 0

    def add(self, u: dict, sign: int = 1) -> None:
        def g(k: str) -> int:
            v = u.get(k)
            return v if isinstance(v, int) else 0

        self.input += sign * g("input_tokens")
        self.output += sign * g("output_tokens")
        self.cache_creation += sign * g("cache_creation_input_tokens")
        self.cache_read += sign * g("cache_read_input_tokens")

    def as_dict(self) -> dict:
        d = {
            "input": self.input,
            "output": self.output,
            "cache_creation": self.cache_creation,
            "cache_read": self.cache_read,
        }
        d["total"] = sum(d.values())
        return d


@dataclass
class _FileState:
    """Priebežne načítaný stav jedného JSONL súboru (číta sa len prírastok)."""

    offset: int = 0
    mtime: float = 0.0
    size: int = 0
    session_id: str | None = None
    cwd: str | None = None
    git_branch: str | None = None
    version: str | None = None
    started_at: str | None = None
    last_at: str | None = None
    custom_title: str | None = None
    ai_title: str | None = None
    agent_name: str | None = None
    summary: str | None = None
    first_prompt: str | None = None
    last_prompt: str | None = None
    prompts: int = 0
    assistant_messages: int = 0
    models: dict[str, int] = field(default_factory=dict)
    usage: _Usage = field(default_factory=_Usage)
    # Podagenti (isSidechain) – staršie verzie ich píšu do toho istého súboru.
    side_usage: _Usage = field(default_factory=_Usage)
    # Claude Code zapisuje jednu odpoveď API ako viac riadkov (po blokoch) s tou
    # istou usage – počítame ju raz, podľa message.id (posledná hodnota vyhráva).
    _usage_by_msg: dict[str, dict] = field(default_factory=dict)

    def feed(self, d: dict) -> None:
        t = d.get("type")
        if t == "summary" and isinstance(d.get("summary"), str):
            self.summary = d["summary"]
            return
        if t == "custom-title" and isinstance(d.get("customTitle"), str):  # overené: názov relácie
            self.custom_title = d["customTitle"]
            return
        if t == "agent-name" and isinstance(d.get("agentName"), str):  # overené: meno agenta relácie
            self.agent_name = d["agentName"]
            return
        if t == "ai-title" and isinstance(d.get("aiTitle"), str):  # GUESS: v 2.1.3xx sa nevyskytuje
            self.ai_title = d["aiTitle"]
            return
        if t not in ("user", "assistant"):
            return
        self.session_id = d.get("sessionId") or self.session_id
        self.cwd = d.get("cwd") or self.cwd
        self.git_branch = d.get("gitBranch") or self.git_branch
        self.version = d.get("version") or self.version
        ts = d.get("timestamp")
        if isinstance(ts, str):
            self.started_at = self.started_at or ts
            if not self.last_at or ts > self.last_at:
                self.last_at = ts
        msg = d.get("message")
        if not isinstance(msg, dict):
            return
        if d.get("isSidechain"):
            if t == "assistant":
                self._count_usage(msg, d, self.side_usage)
            return
        if t == "user":
            if d.get("isMeta") or d.get("isCompactSummary"):
                return
            text = _prompt_text(msg)
            if text:
                self.prompts += 1
                short = _short(text)
                self.first_prompt = self.first_prompt or short
                self.last_prompt = short
        elif self._count_usage(msg, d, self.usage):
            self.assistant_messages += 1
            model = msg.get("model")
            if isinstance(model, str) and model and not model.startswith("<"):
                self.models[model] = self.models.get(model, 0) + 1

    def _count_usage(self, msg: dict, d: dict, into: _Usage) -> bool:
        """Pripočíta usage odpovede; vráti True, ak je to nová odpoveď."""
        mid = msg.get("id") or d.get("uuid")
        if not mid:
            return False
        new = mid not in self._usage_by_msg
        old = self._usage_by_msg.get(mid)
        usage = msg.get("usage")
        if isinstance(usage, dict):
            if old:
                into.add(old, -1)
            into.add(usage)
            self._usage_by_msg[mid] = usage
        elif new:
            self._usage_by_msg[mid] = {}
        return new


def _read_increment(path: Path, st: _FileState) -> None:
    with path.open("rb") as f:
        f.seek(st.offset)
        chunk = f.read()
    end = chunk.rfind(b"\n")
    if end < 0:  # zatiaľ len rozpísaný riadok
        return
    for raw in chunk[: end + 1].splitlines():
        if not raw.strip():
            continue
        try:
            d = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(d, dict):
            st.feed(d)
    st.offset += end + 1


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def running_sessions(directory: Path | None = None) -> dict[str, dict]:
    """Relácie so živým procesom `claude` podľa ~/.claude/sessions: id -> {status, name}."""
    directory = directory or sessions_registry_dir()
    out: dict[str, dict] = {}
    try:
        files = list(directory.glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            pid = int(d.get("pid") or f.stem)
        except (OSError, ValueError, TypeError, AttributeError):
            continue
        sid = d.get("sessionId")
        if isinstance(sid, str) and _alive(pid):
            status, name = d.get("status"), d.get("name")
            out[sid] = {
                "status": status if isinstance(status, str) else None,
                "name": name if isinstance(name, str) and name else None,
            }
    return out


def running_session_ids(directory: Path | None = None) -> set[str]:
    return set(running_sessions(directory))


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


class SessionIndex:
    """Cache stavu súborov; pri každom volaní sa dočíta len to, čo pribudlo."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root
        self._files: dict[Path, _FileState] = {}
        self._lock = threading.Lock()

    @property
    def root(self) -> Path:
        return self._root or projects_dir()

    def _state(self, path: Path, mtime: float, size: int) -> _FileState:
        st = self._files.get(path)
        if st is None or size < st.offset:  # nový alebo prepísaný súbor
            st = self._files[path] = _FileState()
        if size != st.size or mtime != st.mtime:
            _read_increment(path, st)
            st.size, st.mtime = size, mtime
        return st

    def _subagent_usage(self, session_dir: Path, inline: _Usage) -> _Usage:
        """Podagenti: riadky isSidechain v hlavnom súbore (staršie verzie) a samostatné
        súbory <projekt>/<session-id>/subagents/agent-*.jsonl (overené na 2.1.3xx)."""
        total = _Usage()
        parts = [inline]
        sub = session_dir / "subagents"
        if sub.is_dir():
            for f in sub.glob("*.jsonl"):
                try:
                    s = f.stat()
                    st = self._state(f, s.st_mtime, s.st_size)
                except OSError:
                    continue
                parts += [st.usage, st.side_usage]
        for u in parts:
            total.input += u.input
            total.output += u.output
            total.cache_creation += u.cache_creation
            total.cache_read += u.cache_read
        return total

    def list(self, limit: int = 50, now: float | None = None) -> dict:
        root = self.root
        now = time.time() if now is None else now
        if not root.is_dir():
            return {"available": False, "root": str(root), "sessions": [], "total": 0}
        found: list[tuple[float, int, Path]] = []
        for f in root.glob("*/*.jsonl"):
            try:
                s = f.stat()
            except OSError:
                continue
            found.append((s.st_mtime, s.st_size, f))
        found.sort(key=lambda x: x[0], reverse=True)
        running = running_sessions()
        # Keď register procesov existuje (Claude Code 2.1.3xx zapisuje každý proces
        # vrátane `claude -p`), je smerodajný: relácia bez živého procesu nepracuje.
        # Čas posledného zápisu rozhoduje len pri starších verziách bez registra.
        has_registry = sessions_registry_dir().is_dir()
        window = active_seconds()
        out = []
        with self._lock:
            for mtime, size, f in found[:limit]:
                try:
                    st = self._state(f, mtime, size)
                except OSError:
                    continue
                if st.session_id is None and st.first_prompt is None and st.summary is None:
                    continue  # prázdny alebo neznámy súbor
                sid = st.session_id or f.stem
                reg = running.get(sid)
                proc = reg is not None
                status = reg and reg["status"]
                if status == "busy":
                    state = "active"
                elif status:  # proces žije a čaká (idle a pod.)
                    state = "open"
                elif proc:
                    state = "open"
                elif has_registry:
                    state = "idle"
                else:  # bez registra: podľa času posledného zápisu
                    state = "active" if now - mtime <= window else "idle"
                sub = self._subagent_usage(f.with_suffix(""), st.side_usage).as_dict()
                usage = st.usage.as_dict()
                out.append(
                    {
                        "id": sid,
                        "project_dir": st.cwd,
                        "project_name": Path(st.cwd).name if st.cwd else f.parent.name,
                        "title": st.custom_title
                        or (reg and reg["name"])
                        or st.agent_name
                        or st.ai_title
                        or st.summary,
                        "first_prompt": st.first_prompt,
                        "last_prompt": st.last_prompt,
                        "started_at": st.started_at,
                        "last_activity": st.last_at or _iso(mtime),
                        "file_modified": _iso(mtime),
                        "state": state,
                        "process_running": proc,
                        "prompts": st.prompts,
                        "assistant_messages": st.assistant_messages,
                        "models": sorted(st.models, key=st.models.get, reverse=True),
                        "git_branch": st.git_branch,
                        "claude_version": st.version,
                        "tokens": usage if usage["total"] else None,
                        "subagent_tokens": sub if sub["total"] else None,
                        "size_bytes": size,
                    }
                )
            # zahoď cache súborov, ktoré už nie sú v zozname
            keep = {f for _, _, f in found[: limit]}
            for p in list(self._files):
                if p not in keep and p.parent.name != "subagents":
                    del self._files[p]
        return {
            "available": True,
            "root": str(root),
            "active_seconds": window,
            "total": len(found),
            "sessions": out,
        }
