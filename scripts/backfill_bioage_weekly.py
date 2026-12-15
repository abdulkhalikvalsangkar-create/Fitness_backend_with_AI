"""Fill the weekly biological-age input table from stored data.

    python scripts/backfill_bioage_weekly.py                # every user, last WEEKS_KEPT weeks
    python scripts/backfill_bioage_weekly.py --weeks 4
    python scripts/backfill_bioage_weekly.py --user <user_id>

Safe to re-run: a week that already has a row is recalculated in place.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from packages.biological_age.weekly_inputs import WEEKS_KEPT, prune, refresh_week  # noqa: E402
from packages.storage.db import session_scope  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--weeks", type=int, default=WEEKS_KEPT)
    parser.add_argument("--user")
    args = parser.parse_args()

    today = date.today()
    with session_scope() as session:
        if args.user:
            users = [args.user]
        else:
            users = [r[0] for r in session.execute(text("SELECT user_id FROM app_user")).all()]
        for user_id in users:
            for back in range(args.weeks - 1, -1, -1):
                refresh_week(session, user_id, today - timedelta(weeks=back))
            print(f"{user_id}: {args.weeks} weeks")
        print(f"deleted {prune(session, args.user)} rows older than {WEEKS_KEPT} weeks")


if __name__ == "__main__":
    main()
