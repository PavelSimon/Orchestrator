"""Spustenie: `python -m orchestrator`.

Konfigurácia sa načíta z prostredia a zo súboru `.env` (viď `.env.example`).
Predvolene počúva len na 127.0.0.1. Na sprístupnenie v LAN nastav
ORCH_HOST=0.0.0.0 a zároveň prihlásenie (`python -m orchestrator set-password`)
alebo ORCH_API_TOKEN, inak server odmietne štart.

`python -m orchestrator set-password` nastaví/zmení meno a heslo do webu.
"""

import argparse
import logging
import os
import sys


def main() -> None:
    if sys.argv[1:2] == ["set-password"]:
        from .auth import set_password_cli

        sys.exit(set_password_cli(sys.argv[2:]))

    from .auth import LoginConfig
    from .config import api_token, env_flag, is_loopback, load_env_file

    env_file = load_env_file()  # musí byť pred importom modulov, ktoré čítajú prostredie

    import uvicorn

    from .app import create_app

    p = argparse.ArgumentParser(description="LAN orchestrátor AI práce")
    p.add_argument("--host", default=os.getenv("ORCH_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("ORCH_PORT", "8000")))
    args = p.parse_args()
    logging.basicConfig(level=os.getenv("ORCH_LOG_LEVEL", "INFO"))
    log = logging.getLogger("orchestrator")
    if env_file:
        log.info("Konfigurácia načítaná z %s", env_file)

    if not is_loopback(args.host) and not api_token() and not LoginConfig.from_env() and not env_flag("ORCH_ALLOW_NO_AUTH"):
        sys.exit(
            f"Odmietam počúvať na {args.host} bez prihlásenia ani ORCH_API_TOKEN – ktokoľvek v sieti by mohol "
            "spúšťať úlohy na tvoj účet. Nastav token (napr. `python -c 'import secrets;"
            "print(secrets.token_urlsafe(32))'`) alebo ORCH_ALLOW_NO_AUTH=1."
        )
    # Skutočná adresa pre stránku Nastavenia (môže prísť aj z argumentov).
    os.environ["ORCH_HOST"], os.environ["ORCH_PORT"] = args.host, str(args.port)
    uvicorn.run(create_app(), host=args.host, port=args.port, server_header=False)


if __name__ == "__main__":
    main()
