"""Stav a prihlásenie CLI nástrojov predplatného (claude, codex, gemini) na serveri.

Prihlásenie robí vždy používateľ sám v oficiálnom CLI. Orchestrátor len otvorí
okno Terminálu **na serveri** s pevným príkazom (napr. `claude auth login`).
Prihlasovací odkaz, kód ani token cez orchestrátor neprechádzajú a nič z nich
sa neukladá. Zo stavu prihlásenia sa vracia len to, či je CLI prihlásené,
spôsobom prihlásenia a typom predplatného.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass

from .claude_cli import cli_env


@dataclass(frozen=True)
class CLITool:
    name: str
    label: str
    bin_env: str
    login_args: tuple[str, ...]
    status_args: tuple[str, ...] | None
    login_hint: str
    install_hint: str = ""


TOOLS: dict[str, CLITool] = {
    "claude": CLITool(
        "claude", "Claude Code", "ORCH_CLAUDE_BIN", ("auth", "login"), ("auth", "status", "--json"),
        "Otvorí sa prehliadač na serveri; prihlás sa účtom s predplatným Claude.",
        "curl -fsSL https://claude.ai/install.sh | bash",
    ),
    "codex": CLITool(
        "codex", "Codex CLI", "ORCH_CODEX_BIN", ("login",), ("login", "status"),
        "Prihlásenie účtom ChatGPT. Adaptér pre Codex v orchestrátore ešte nie je.",
        "npm install -g @openai/codex@latest",
    ),
    "gemini": CLITool(
        "gemini", "Gemini CLI", "ORCH_GEMINI_BIN", (), None,
        "Spustí Gemini CLI; zvoľ „Login with Google“ a potom ho ukonči (/quit). Adaptér ešte nie je.",
        "npm install -g @google/gemini-cli@latest",
    ),
}

# Polia zo `claude auth status --json`, ktoré smú ísť do webu.
_CLAUDE_STATUS_FIELDS = ("loggedIn", "authMethod", "apiProvider", "subscriptionType", "loginExpiresAt")

LOGIN_COOLDOWN = 10.0  # s – ochrana pred otvorením desiatok okien
_last_login: dict[str, float] = {}


def summarize_error(text: str) -> str:
    """Z dlhej chyby (napr. Node stack trace) spraví jednu zrozumiteľnú vetu."""
    text = (text or "").strip()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    first = first.removeprefix("Error:").strip()
    if "ENOENT" in text:
        return "Inštalácia je neúplná alebo poškodená: chýba spustiteľný súbor (ENOENT)."
    if "EACCES" in text:
        return "Chýbajú práva na spustenie (EACCES)."
    return first[:160] + ("…" if len(first) > 160 else "") if first else "neznáma chyba"


def tool_bin(tool: CLITool) -> str | None:
    custom = os.getenv(tool.bin_env)
    if custom:
        return custom if os.path.isfile(custom) and os.access(custom, os.X_OK) else None
    return shutil.which(tool.name)


async def _run(args: list[str], timeout: float = 20) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        env=cli_env(),
        cwd=tempfile.gettempdir(),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return -1, "", f"neodpovedalo do {timeout:.0f} s"
    return proc.returncode or 0, out.decode(errors="replace").strip(), err.decode(errors="replace").strip()


async def tool_status(name: str) -> dict:
    tool = TOOLS[name]
    path = tool_bin(tool)
    st: dict = {"name": name, "label": tool.label, "installed": bool(path), "path": path,
                "login_command": shlex.join([name, *tool.login_args]), "login_hint": tool.login_hint,
                "version": None, "logged_in": None, "state": "unknown", "detail": None, "error": None,
                "install_command": tool.install_hint}  # fmt: skip
    if not path:
        st["state"] = "missing"
        st["detail"] = f"Nenájdené v PATH servera. Nainštaluj ho alebo nastav {tool.bin_env}."
        return st
    code, out, err = await _run([path, "--version"], timeout=10)
    if code != 0:
        # Spúšťač existuje, ale CLI sa nedá spustiť (napr. chýba natívna binárka po aktualizácii).
        st["state"] = "broken"
        st["detail"] = summarize_error(err or out) + " Preinštaluj ho."
        st["error"] = (err or out)[:2000] or None
        return st
    st["version"] = out.splitlines()[0][:80] if out else None
    if tool.status_args is None:
        st["detail"] = "Stav prihlásenia toto CLI nevie ukázať."
        return st
    code, out, err = await _run([path, *tool.status_args])
    if name == "claude":
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            st["detail"] = summarize_error(err or out or f"exit {code}")
            st["error"] = (err or out)[:2000] or None
            return st
        st["auth"] = {k: data.get(k) for k in _CLAUDE_STATUS_FIELDS if k in data}
        st["logged_in"] = bool(data.get("loggedIn"))
    else:
        st["logged_in"] = code == 0
        st["detail"] = summarize_error(out or err) if (out or err) else None
    st["state"] = "logged_in" if st["logged_in"] else "logged_out"
    return st


async def all_status() -> list[dict]:
    return list(await asyncio.gather(*(tool_status(n) for n in TOOLS)))


class LoginLaunchError(Exception):
    pass


def _script(command_line: str, title: str) -> str:
    lines = [
        "#!/bin/sh",
        'rm -f -- "$0"',  # skript sa po spustení sám zmaže
        f"echo {shlex.quote(f'Orchestrátor: {title}')}",
        "echo",
    ]
    if os.getenv("CLAUDE_CONFIG_DIR"):
        lines.append(f"export CLAUDE_CONFIG_DIR={shlex.quote(os.environ['CLAUDE_CONFIG_DIR'])}")
    lines += [
        command_line,
        "echo",
        "echo 'Hotovo. Vráť sa do orchestrátora a klikni na „Skontrolovať“. Okno môžeš zavrieť.'",
    ]
    return "\n".join(lines) + "\n"


def _write_script(content: str, suffix: str) -> str:
    fd, p = tempfile.mkstemp(prefix="orch-login-", suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(p, 0o700)
    return p


def _terminal_cmd(script: str) -> tuple[list[str], str]:
    system = platform.system()
    if system == "Darwin":
        # .command súbor otvorí Terminal.app bez povolenia Automation (AppleScript).
        return ["open", "-a", "Terminal", script], "Terminal.app"
    if system == "Linux":
        if not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
            raise LoginLaunchError("Server nemá grafické prostredie (DISPLAY).")
        for term, args in (
            ("x-terminal-emulator", ["-e"]),
            ("gnome-terminal", ["--"]),
            ("konsole", ["-e"]),
            ("xfce4-terminal", ["-x"]),
            ("xterm", ["-e"]),
        ):
            exe = shutil.which(term)
            if exe:
                return [exe, *args, "sh", "-c", f'sh {shlex.quote(script)}; exec "${{SHELL:-sh}}"'], term
        raise LoginLaunchError("Na serveri sa nenašiel žiadny terminál.")
    raise LoginLaunchError(f"Otvorenie terminálu na {system} zatiaľ nie je podporené.")


def launch_login(name: str, action: str = "login") -> dict:
    """Otvorí na serveri okno terminálu s prihlásením (action="login") alebo
    preinštalovaním (action="install") CLI. Príkazy sú pevné, nič od klienta."""
    tool = TOOLS[name]
    path = tool_bin(tool)
    if action == "install":
        if not tool.install_hint:
            raise LoginLaunchError(f"Pre {tool.label} nepoznám inštalačný príkaz.")
        # Login shell (-l), aby bol v PATH npm/brew z profilu používateľa.
        line = f"$SHELL -lc {shlex.quote(tool.install_hint)}"
        shown, title = tool.install_hint, f"inštalácia {tool.label}"
        win_line = tool.install_hint
    elif action == "login":
        if not path:
            raise LoginLaunchError(f"{tool.label} nie je na serveri nainštalované.")
        line = shlex.join([path, *tool.login_args])
        shown, title = shlex.join([name, *tool.login_args]), f"prihlásenie do {tool.label}"
        win_line = subprocess.list2cmdline([path, *tool.login_args])
    else:
        raise LoginLaunchError("Neznáma akcia.")
    key = f"{name}:{action}"
    wait = LOGIN_COOLDOWN - (time.monotonic() - _last_login.get(key, -LOGIN_COOLDOWN))
    if wait > 0:
        raise LoginLaunchError(f"Okno sa práve otvára, skús znova o {wait:.0f} s.")
    if platform.system() == "Windows":
        cmd = ["cmd", "/c", "start", "", "cmd", "/k", win_line]
        method, script = "cmd.exe", None
    else:
        script = _write_script(_script(line, title), ".command")
        try:
            cmd, method = _terminal_cmd(script)
        except LoginLaunchError:
            os.unlink(script)
            raise
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)  # fmt: skip
    except OSError as e:
        if script:
            os.unlink(script)
        raise LoginLaunchError(f"Terminál sa nepodarilo spustiť: {e}") from e
    _last_login[key] = time.monotonic()
    return {"launched": True, "method": method, "command": shown}
