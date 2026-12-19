"""Spustenie: `python -m orchestrator` (počúva na 0.0.0.0:8000, dostupné v LAN)."""

import argparse
import logging


def main() -> None:
    import uvicorn

    from .app import create_app

    p = argparse.ArgumentParser(description="LAN orchestrátor AI práce")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
