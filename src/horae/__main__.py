"""Command line entry point."""

from __future__ import annotations

import argparse
import logging
import secrets
import sys

from horae.config import Settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="horae", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the Horae core")
    sub.add_parser("token", help="print a new random bearer token")
    args = parser.parse_args(argv)

    if args.command == "token":
        print(secrets.token_urlsafe(32))
        return 0

    settings = Settings.from_env()
    if not settings.tokens and not settings.auth_disabled:
        print(
            "No API tokens configured. Set HORAE_TOKENS (create one with `horae token`), "
            "or set HORAE_AUTH_DISABLED=1 for local development.",
            file=sys.stderr,
        )
        return 2

    import uvicorn

    from horae.api import create_app

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
