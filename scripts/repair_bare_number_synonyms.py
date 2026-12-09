"""One-off repair: a research job whose token was a bare INS/E-number (e.g.
"330") published a real chemical dossier successfully, but only ever
recorded the canonical name ("Citric Acid") as a searchable synonym - never
the bare token itself. Fixed going forward in packages/jobs/handlers.py
(research_chemical's success path now also records the raw token); this
repairs the handful of jobs that already ran before that fix, so entries
like "330"/"331" stop showing as unresolved on every future scan despite
already having a published dossier.

    python scripts/repair_bare_number_synonyms.py

Idempotent and safe to re-run: add_synonym() is an upsert, and this only
ever reads job rows whose idempotency_key starts with "chem:" and writes
chemical_synonym rows for the bare-number ones among them.
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from packages.storage.db import session_scope  # noqa: E402
from packages.storage.repositories.chemicals import ChemicalRepository  # noqa: E402


def main() -> int:
    with session_scope() as session:
        rows = session.execute(
            text(
                "SELECT idempotency_key, result FROM job "
                "WHERE job_type = 'chemical_research' AND status = 'succeeded' "
                "AND idempotency_key LIKE 'chem:%'"
            )
        ).mappings().all()

        repo = ChemicalRepository(session)
        repaired = 0
        for row in rows:
            token = row["idempotency_key"].removeprefix("chem:")
            # Only bare 3-4 digit INS/E-number tokens hit this gap.
            if not (token.isdigit() and 3 <= len(token) <= 4):
                continue

            raw_result = row["result"]
            if isinstance(raw_result, dict):
                result = raw_result
            elif raw_result:
                result = json.loads(raw_result)
            else:
                result = {}

            chemical_id = result.get("chemical_id")
            if not chemical_id or result.get("status") not in ("published", "drafted"):
                continue

            repo.add_synonym(chemical_id, token, kind="synonym")
            print(f"repaired: chem:{token} -> {chemical_id}")
            repaired += 1

        print(f"done. {repaired} synonym(s) added/confirmed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
