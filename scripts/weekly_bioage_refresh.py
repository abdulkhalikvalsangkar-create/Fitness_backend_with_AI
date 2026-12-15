"""Weekly job: bring every user's biological-age inputs up to date.

Recalculates this week and last week for every user, then deletes weeks older
than the last WEEKS_KEPT. Run it from cron early on Monday, after the week has
turned over:

    30 0 * * 1  cd <project> && <virtualenv>/bin/python scripts/weekly_bioage_refresh.py

Rows are also refreshed whenever a user syncs data; this job covers users who
did not sync, whose last week would otherwise never be closed off or pruned.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text  # noqa: E402

from packages.biological_age.weekly_inputs import WEEKS_KEPT, prune, refresh_recent_weeks  # noqa: E402
from packages.storage.db import session_scope  # noqa: E402


def main() -> None:
    with session_scope() as session:
        users = [r[0] for r in session.execute(text("SELECT user_id FROM app_user")).all()]
        failed = 0
        for user_id in users:
            try:
                refresh_recent_weeks(session, user_id)
            except Exception as exc:  # one user's bad data must not stop the rest
                failed += 1
                print(f"{user_id}: {type(exc).__name__}: {exc}")
        removed = prune(session)
        print(f"refreshed {len(users) - failed}/{len(users)} users; deleted {removed} rows older than {WEEKS_KEPT} weeks")


if __name__ == "__main__":
    main()
