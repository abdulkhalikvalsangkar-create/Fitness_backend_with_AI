"""One-off repair: research_chemical()'s success path used to only ever
record the *canonical* name (e.g. "Citric Acid") as a searchable synonym on
a newly-published dossier -- never the raw text actually printed on the
label ("330", "STABILIZERS - E1422", ...). So a dossier could publish
successfully and still show as unresolved on every later scan, because
nothing links the exact label text to it. Also, the E/INS-number regex used
to miss 4-digit codes and the "INS" prefix, so dossiers researched before
that fix landed never got an `e_number` recorded either, even when the
token clearly was one -- affecting the Chemicals/Additives tab
classification (is_chemical/is_additive) as well as resolution via the
e_number ladder rung.

Both gaps are fixed going forward in packages/jobs/handlers.py and
packages/product/resolver.py; this repairs every job that already ran
before those fixes existed, whatever the token looked like -- not just
bare numbers.

    python scripts/repair_bare_number_synonyms.py

Idempotent and safe to re-run: add_synonym()/upsert_chemical() are upserts,
and this only ever reads job rows whose idempotency_key starts with "chem:".
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402

from packages.product.chem_cache import invalidate  # noqa: E402
from packages.product.resolver import extract_identifiers  # noqa: E402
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
        repaired_synonyms = 0
        repaired_e_numbers = 0

        for row in rows:
            token = row["idempotency_key"].removeprefix("chem:")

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
            repaired_synonyms += 1
            print(f"synonym: chem:{token} -> {chemical_id}")

            e_number = extract_identifiers(token).get("e_number")
            if e_number:
                # upsert_chemical() writes a whole dossier, not one field —
                # several of its columns are unconditional replaces
                # (functions, review_status, display_name), so calling it
                # with only chemical_id/e_number would reset those as a side
                # effect. A direct, narrow, NULL-guarded UPDATE touches only
                # the one column this repair is actually about.
                result_proxy = session.execute(
                    text(
                        "UPDATE chemical SET e_number = :e_number "
                        "WHERE chemical_id = :chemical_id AND e_number IS NULL"
                    ),
                    {"chemical_id": chemical_id, "e_number": e_number},
                )
                if result_proxy.rowcount:
                    invalidate()
                    repaired_e_numbers += 1
                    print(f"e_number: {chemical_id} -> {e_number}")

        print(
            f"done. {repaired_synonyms} synonym(s), "
            f"{repaired_e_numbers} e_number(s) added/confirmed."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
