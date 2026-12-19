"""Volanie prihláseného `claude` CLI (Claude Code) v neinteraktívnom režime.

Takto orchestrátor využíva predplatné používateľa bez API kľúča. Zásady:

- spúšťa sa **oficiálne, nemodifikované** `claude -p`; prihlásenie si robí
  používateľ sám (`claude auth login`), orchestrátor tokeny nečíta ani neukladá;
- proces dostane **len minimálne prostredie** (žiadne kľúče ani iné premenné
  servera) a vypnutú telemetriu, hlásenie chýb a automatické aktualizácie;
- beží v **prázdnom dočasnom priečinku**, bez nástrojov (`--tools ""`), bez MCP
  serverov, bez používateľských nastavení a bez ukladania relácie, takže model
  len odpovedá textom a nič nečíta ani nemení na disku;
- zadanie ide cez stdin, nie cez argumenty (tie vidí `ps`).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time

# Premenné, ktoré CLI potrebuje na beh a na nájdenie prihlásenia v keychaine.
_PASS_THROUGH = ("HOME", "USER", "LOGNAME", "PATH", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "CLAUDE_CONFIG_DIR")

# Vypnutie všetkej nepodstatnej komunikácie CLI (telemetria, chyby, aktualizácie).
_PRIVACY_ENV = {
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_AUTOUPDATER": "1",
    "DISABLE_BUG_COMMAND": "1",
}


class ClaudeCLIError(Exception):
    def __init__(self, kind: str, message: str, retryable: bool):
        super().__init__(message)
        self.kind = kind
        self.retryable = retryable


def claude_bin() -> str:
    return os.getenv("ORCH_CLAUDE_BIN") or shutil.which("claude") or "claude"


def cli_env() -> dict[str, str]:
    env = {k: os.environ[k] for k in _PASS_THROUGH if k in os.environ}
    env.update(_PRIVACY_ENV)
    return env


def build_cmd(
    model: str, system: str, json_schema: dict | None = None, session_id: str | None = None, resume: bool = False
) -> list[str]:
    """``session_id`` zapne trvalú reláciu (konverzácie): prvé volanie ``--session-id``,
    ďalšie ``--resume``. Bez neho sa relácia neukladá."""
    if session_id:
        session = ["--resume", session_id] if resume else ["--session-id", session_id]
    else:
        session = ["--no-session-persistence"]
    cmd = [
        claude_bin(),
        "-p",
        "--output-format", "stream-json", "--verbose",  # stream kvôli udalostiam o limitoch
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        *session,
        "--model", model,
        "--system-prompt", system,
    ]  # fmt: skip
    if json_schema is not None:
        cmd += ["--json-schema", json.dumps(json_schema, ensure_ascii=False)]
    return cmd


def _classify(message: str) -> ClaudeCLIError:
    m = message.lower()
    if any(w in m for w in ("authenticat", "login", "logged in", "signed in", "sign in", "oauth", "api key")):
        return ClaudeCLIError("auth", message + " – prihlás sa: `claude auth login`", retryable=False)
    if any(w in m for w in ("rate limit", "usage limit", "limit reached", "overloaded", "429", "529")):
        return ClaudeCLIError("rate_limited", message, retryable=True)
    return ClaudeCLIError("provider_error", message, retryable=True)


async def run_claude_cli(
    prompt: str,
    *,
    system: str,
    model: str,
    json_schema: dict | None = None,
    timeout: float | None = None,
    session_id: str | None = None,
    resume: bool = False,
    cwd: str | None = None,
) -> dict:
    """Spustí `claude -p` a vráti jeho JSON výsledok (kľúče result, structured_output, usage…).

    ``session_id`` + ``cwd``: trvalá relácia v stálom priečinku (Claude Code hľadá
    reláciu podľa priečinka, preto musí byť pri každom volaní rovnaký).
    """
    timeout = timeout or float(os.getenv("ORCH_CLAUDE_TIMEOUT", "900"))
    with tempfile.TemporaryDirectory(prefix="orch-claude-") as tmp:
        try:
            proc = await asyncio.create_subprocess_exec(
                *build_cmd(model, system, json_schema, session_id, resume),
                cwd=cwd or tmp,
                env=cli_env(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as e:
            raise ClaudeCLIError("invalid_request", f"`claude` CLI sa nenašlo ({e}). Nastav ORCH_CLAUDE_BIN.", False) from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout)
        except asyncio.TimeoutError as e:
            proc.kill()
            await proc.wait()
            raise ClaudeCLIError("timeout", f"claude CLI neodpovedalo do {timeout:.0f} s", True) from e
        except asyncio.CancelledError:  # zastavené z webu – proces nesmie ostať bežať
            if proc.returncode is None:
                proc.kill()
            raise

    data = parse_stream(out.decode(errors="replace"))
    if not data:
        msg = (err.decode().strip() or out.decode().strip() or f"exit {proc.returncode}")[:2000]
        raise _classify(msg)
    if data.get("is_error"):
        raise _classify(str(data.get("result") or data.get("subtype") or "neznáma chyba")[:2000])
    return data


# Posledný známy stav limitov predplatného podľa udalostí `rate_limit_event` z CLI
# (kľúč = typ limitu, napr. five_hour / seven_day). Len v pamäti procesu.
RATE_LIMITS: dict[str, dict] = {}
_RATE_FIELDS = ("status", "resetsAt", "rateLimitType", "utilization", "overageStatus", "isUsingOverage", "surpassedThreshold")


def _record_rate_limit(info: dict) -> None:
    clean = {k: info[k] for k in _RATE_FIELDS if k in info}
    clean["seen_at"] = time.time()
    RATE_LIMITS[str(info.get("rateLimitType") or "unknown")] = clean


def parse_stream(text: str) -> dict:
    """Z výstupu `--output-format stream-json` vyberie záverečný výsledok.

    Zaznamená aj informácie o limitoch predplatného. Zvládne aj starší výstup
    `--output-format json` (jeden JSON objekt).
    """
    result: dict = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        t = ev.get("type")
        if t == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
            _record_rate_limit(ev["rate_limit_info"])
        elif t == "result" or (t is None and ("result" in ev or "is_error" in ev)):
            result = ev
    return result


def usage_of(data: dict) -> dict:
    """Normalizovaná spotreba jedného volania CLI (viď usage.py)."""
    u = data.get("usage") or {}
    mu = data.get("modelUsage") or {}
    ctx = max((m.get("contextWindow") or 0 for m in mu.values() if isinstance(m, dict)), default=0) or None
    return {
        "input_tokens": u.get("input_tokens", 0),
        "output_tokens": u.get("output_tokens", 0),
        "cache_read_tokens": u.get("cache_read_input_tokens", 0),
        "cache_write_tokens": u.get("cache_creation_input_tokens", 0),
        "cost_usd": data.get("total_cost_usd"),
        "duration_ms": data.get("duration_ms"),
        "context_window": ctx,
        "models": list(mu) or None,
        "via": "claude-cli",
    }
