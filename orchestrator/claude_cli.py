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


def build_cmd(model: str, system: str, json_schema: dict | None = None) -> list[str]:
    cmd = [
        claude_bin(),
        "-p",
        "--output-format", "json",
        "--tools", "",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--no-session-persistence",
        "--model", model,
        "--system-prompt", system,
    ]  # fmt: skip
    if json_schema is not None:
        cmd += ["--json-schema", json.dumps(json_schema, ensure_ascii=False)]
    return cmd


def _classify(message: str) -> ClaudeCLIError:
    m = message.lower()
    if any(w in m for w in ("authenticate", "login", "logged in", "oauth", "api key")):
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
) -> dict:
    """Spustí `claude -p` a vráti jeho JSON výsledok (kľúče result, structured_output, usage…)."""
    timeout = timeout or float(os.getenv("ORCH_CLAUDE_TIMEOUT", "900"))
    with tempfile.TemporaryDirectory(prefix="orch-claude-") as workdir:
        try:
            proc = await asyncio.create_subprocess_exec(
                *build_cmd(model, system, json_schema),
                cwd=workdir,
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

    try:
        data = json.loads(out.decode() or "{}")
    except json.JSONDecodeError:
        data = {}
    if not data:
        msg = (err.decode().strip() or out.decode().strip() or f"exit {proc.returncode}")[:2000]
        raise _classify(msg)
    if data.get("is_error"):
        raise _classify(str(data.get("result") or data.get("subtype") or "neznáma chyba")[:2000])
    return data


def usage_of(data: dict) -> dict:
    u = data.get("usage") or {}
    return {"input_tokens": u.get("input_tokens", 0), "output_tokens": u.get("output_tokens", 0), "via": "claude-cli"}
