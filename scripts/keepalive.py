"""Cron-job keep-alive ping, against cPanel/Passenger's idle timeout.

Passenger spins down an idle app process after a host-controlled timeout
(commonly 5-15 minutes on shared cPanel hosting, not something this account
can usually change). The next request after that pays full cold-start cost:
a new Python process, re-importing the app, rebuilding the DB connection
pool, reloading the in-memory vector indexes -- regardless of which action
that request happens to be. It is not specific to `chat`; it is whichever
action is unlucky enough to be first after idle.

This script makes one unauthenticated GET to `/` (see apps/api/main.py
`status_endpoint` -- no auth required, and it already pings the database),
so running it on a schedule keeps the process warm between real user
requests. It is deliberately stdlib-only: no project imports, no
virtualenv required, so the cron command can call the system `python3`
directly without activating anything first.

Usage (the cPanel cron command):
    python3 scripts/keepalive.py
    python3 scripts/keepalive.py --url https://fitness.moveneticsdigital.com/
    python3 scripts/keepalive.py --timeout 20

Exit code 0 on a 2xx/3xx response, 1 otherwise -- so cron's own failure
notifications (if you set MAILTO) fire on a real outage, not silently.
"""

from __future__ import annotations

import argparse
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = "https://fitness.moveneticsdigital.com/"


def ping(url: str, timeout: float) -> int:
    started = time.monotonic()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            elapsed_ms = (time.monotonic() - started) * 1000
            print(f"keepalive OK: {response.status} in {elapsed_ms:.0f}ms -- {url}")
            return 0
    except urllib.error.HTTPError as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        # A 4xx/5xx still means the process is awake and answering -- that's
        # the thing this script cares about, not the exact status code.
        print(f"keepalive reached the server: HTTP {exc.code} in {elapsed_ms:.0f}ms -- {url}")
        return 0
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        print(f"keepalive FAILED after {elapsed_ms:.0f}ms: {exc} -- {url}")
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Ping the API to keep its Passenger process warm")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"default: {DEFAULT_URL}")
    parser.add_argument("--timeout", type=float, default=15.0, help="seconds, default 15")
    args = parser.parse_args()
    return ping(args.url, args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
