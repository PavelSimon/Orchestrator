"""Prihlásenie do webu: meno a heslo, relácia v podpísanom cookie.

V `.env` je len meno a **hash** hesla (scrypt so soľou), nie heslo samotné.
Hash sa nedá vrátiť späť na heslo; pri prihlásení sa zadané heslo zahashuje
rovnako a výsledky sa porovnajú. Heslo nastavuje/mení príkaz

    python -m orchestrator set-password

ktorý heslo vypýta (bez zobrazenia) a zapíše do `.env`:

    ORCH_AUTH_USER=pavel
    ORCH_AUTH_PASSWORD_HASH=scrypt:65536:8:1:<soľ>:<hash>
    ORCH_SESSION_SECRET=<náhodný kľúč na podpis cookie>

Relácia je cookie `orch_session` = `meno|platnosť|podpis` (HMAC-SHA256). Kľúč podpisu
závisí od ORCH_SESSION_SECRET aj od hashu hesla, takže zmena hesla odhlási všetky
prehliadače. ORCH_API_TOKEN (Bearer) ďalej funguje pre skripty a API.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import os
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path

COOKIE = "orch_session"
# scrypt: N=2^16, r=8, p=1 → ~64 MiB pamäte a desatiny sekundy na pokus (odporúčanie OWASP je N≥2^15).
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**16, 8, 1
MIN_PASSWORD = 10


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=256 * 1024 * 1024, dklen=32)


def hash_password(password: str) -> str:
    """Vráti `scrypt:N:r:p:soľ:hash` (bez znakov `$`, aby sa v .env/shelli nič nerozbalilo)."""
    salt = secrets.token_bytes(16)
    dk = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt:{SCRYPT_N}:{SCRYPT_R}:{SCRYPT_P}:{_b64(salt)}:{_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, dk = stored.split(":")
        if algo != "scrypt":
            return False
        got = _scrypt(password, _unb64(salt), int(n), int(r), int(p))
        return hmac.compare_digest(got, _unb64(dk))
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True)
class LoginConfig:
    user: str
    password_hash: str
    secret: str
    max_age: int  # sekundy

    @classmethod
    def from_env(cls) -> LoginConfig | None:
        user = (os.getenv("ORCH_AUTH_USER") or "").strip()
        ph = (os.getenv("ORCH_AUTH_PASSWORD_HASH") or "").strip()
        if not user or not ph:
            return None
        days = float(os.getenv("ORCH_SESSION_DAYS") or 30)
        return cls(user, ph, os.getenv("ORCH_SESSION_SECRET") or "", int(days * 86400))

    def _key(self) -> bytes:
        # Bez ORCH_SESSION_SECRET stačí hash hesla (je tajný rovnako ako .env).
        return hashlib.sha256(f"orch-session\0{self.secret}\0{self.password_hash}".encode()).digest()

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self._key(), payload.encode(), hashlib.sha256).digest())

    def check_credentials(self, user: str, password: str) -> bool:
        ok_pw = verify_password(password, self.password_hash)  # vždy, aby čas nezávisel od mena
        return hmac.compare_digest(user.strip().encode(), self.user.encode()) and ok_pw

    def issue(self, now: float | None = None) -> str:
        exp = int((now or time.time()) + self.max_age)
        payload = f"{_b64(self.user.encode())}|{exp}"
        return f"{payload}|{self._sign(payload)}"

    def session_user(self, cookie: str | None, now: float | None = None) -> str | None:
        if not cookie:
            return None
        try:
            u, exp, sig = cookie.split("|")
            payload = f"{u}|{exp}"
            if not hmac.compare_digest(sig, self._sign(payload)):
                return None
            if int(exp) < (now or time.time()):
                return None
            user = _unb64(u).decode()
        except (ValueError, UnicodeDecodeError):
            return None
        return user if user == self.user else None


class LoginThrottle:
    """Po opakovaných chybných pokusoch z jednej adresy prihlásenie na chvíľu zablokuje."""

    def __init__(self, limit: int = 8, window: float = 300.0):
        self.limit, self.window = limit, window
        self._fails: dict[str, list[float]] = {}

    def _recent(self, ip: str, now: float) -> list[float]:
        xs = [t for t in self._fails.get(ip, []) if now - t < self.window]
        self._fails[ip] = xs
        return xs

    def blocked(self, ip: str, now: float | None = None) -> bool:
        return len(self._recent(ip, now or time.time())) >= self.limit

    def fail(self, ip: str, now: float | None = None) -> None:
        now = now or time.time()
        self._recent(ip, now).append(now)

    def reset(self, ip: str) -> None:
        self._fails.pop(ip, None)


# --- príkaz `python -m orchestrator set-password` -----------------------------------


def update_env_file(path: Path, values: dict[str, str]) -> None:
    """Nahradí alebo doplní `KEY=VALUE` riadky; ostatný obsah (aj komentáre) nechá tak."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    left = dict(values)
    out = []
    for line in lines:
        key = line.strip().removeprefix("export ").partition("=")[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in left:
            out.append(f"{key}={left.pop(key)}")
        else:
            out.append(line)
    if left:
        if out and out[-1].strip():
            out.append("")
        out.append("# --- Prihlásenie do webu (python -m orchestrator set-password) ---")
        out += [f"{k}={v}" for k, v in left.items()]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def set_password_cli(argv: list[str]) -> int:
    import argparse

    p = argparse.ArgumentParser(
        prog="python -m orchestrator set-password",
        description="Nastaví alebo zmení meno a heslo do webu. Do .env sa zapíše len hash hesla.",
    )
    p.add_argument("--user", help="prihlasovacie meno (predvolene doterajšie, inak meno účtu)")
    p.add_argument("--env-file", help="cesta k .env (predvolene ORCH_ENV_FILE alebo ./.env)")
    a = p.parse_args(argv)

    from .config import load_env_file

    env_path = Path(a.env_file or os.getenv("ORCH_ENV_FILE") or ".env").expanduser()
    load_env_file(env_path)
    default_user = os.getenv("ORCH_AUTH_USER") or getpass.getuser()
    user = a.user
    if not user:
        user = (input(f"Meno [{default_user}]: ") if sys.stdin.isatty() else "").strip() or default_user
    if any(c in user for c in "|\n\r ") or not user:
        print("Meno nesmie byť prázdne ani obsahovať medzery či znak |.", file=sys.stderr)
        return 2
    if not sys.stdin.isatty():
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Nové heslo (nezobrazuje sa): ")
        if getpass.getpass("Zopakuj heslo: ") != password:
            print("Heslá sa nezhodujú, nič som nezmenil.", file=sys.stderr)
            return 1
    if len(password) < MIN_PASSWORD:
        print(f"Heslo musí mať aspoň {MIN_PASSWORD} znakov, nič som nezmenil.", file=sys.stderr)
        return 1
    values = {"ORCH_AUTH_USER": user, "ORCH_AUTH_PASSWORD_HASH": hash_password(password)}
    if not os.getenv("ORCH_SESSION_SECRET"):
        values["ORCH_SESSION_SECRET"] = secrets.token_urlsafe(32)
    update_env_file(env_path, values)
    print(f"Hotovo: meno „{user}“ a hash hesla sú v {env_path.resolve()} (práva 600).")
    print("Heslo samotné sa nikde neuložilo. Reštartuj server, aby zmenu načítal, napr.:")
    print("  launchctl kickstart -k gui/$(id -u)/local.orchestrator")
    return 0
