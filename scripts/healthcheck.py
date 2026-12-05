"""Minimal HTTP health probe used by docker compose healthchecks."""

from __future__ import annotations

import sys
import urllib.request


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: healthcheck.py <url>", file=sys.stderr)
        return 2
    url = sys.argv[1]
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            if response.status == 200:
                return 0
            print(f"unexpected status {response.status} for {url}", file=sys.stderr)
            return 1
    except Exception as exc:  # noqa: BLE001 - probe reports any failure
        print(f"healthcheck failed for {url}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
