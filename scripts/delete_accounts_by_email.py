"""Permanently delete every account on this server that has a given email.

    python scripts/delete_accounts_by_email.py someone@example.com

Lists the accounts and asks for confirmation first. Uses the same erasure as the
app's "Delete account". The Firebase sign-in is not touched, so the person can
log in again and gets a fresh, empty account. Take a database export first:
there is no undo.
"""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from packages.account.deletion import delete_user_data, remove_files  # noqa: E402
from packages.storage.db import session_scope  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("email")
    email = parser.parse_args().email.strip()
    if not email:
        raise SystemExit("An email is required.")

    files = []
    with session_scope() as session:
        rows = session.execute(
            text(
                "SELECT u.user_id, u.external_id, u.created_at, "
                "(SELECT COUNT(*) FROM conversation_turn c WHERE c.user_id = u.user_id) AS chats, "
                "(SELECT MAX(a.created_at) FROM auth_session a WHERE a.user_id = u.user_id) AS last_login "
                "FROM app_user u WHERE u.email = :email ORDER BY u.created_at"
            ),
            {"email": email},
        ).mappings().all()
        if not rows:
            raise SystemExit("No account has that email.")
        for row in rows:
            print(
                f"{row['user_id']}  sign-in id={row['external_id']}  created={row['created_at']}  "
                f"chats={row['chats']}  last login={row['last_login']}"
            )

        phrase = f"DELETE {len(rows)}"
        if input(f"Type '{phrase}' to permanently delete these accounts: ").strip() != phrase:
            raise SystemExit("Nothing deleted.")
        for row in rows:
            counts, paths = delete_user_data(session, row["user_id"])
            files.extend(paths)
            print(row["user_id"], counts)

    # Only after the database commit, so a failed run leaves the uploads in place.
    remove_files(files)
    print(f"Deleted {len(rows)} account(s).")


if __name__ == "__main__":
    main()
