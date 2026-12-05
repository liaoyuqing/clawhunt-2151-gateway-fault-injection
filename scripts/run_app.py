"""Cross-platform uvicorn launcher.

psycopg's async mode cannot run on the Windows Proactor event loop, so on
Windows this launcher selects the selector loop before uvicorn starts its
own event loop. On Linux the default selector loop is used unchanged.
"""

from __future__ import annotations

import argparse
import asyncio
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app", help="ASGI application, e.g. gateway.main:app")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--log-level", default="info")
    args = parser.parse_args()

    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    import uvicorn

    uvicorn.run(args.app, host=args.host, port=args.port, log_level=args.log_level, loop="asyncio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
