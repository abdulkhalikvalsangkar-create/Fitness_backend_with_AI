"""research_chemical: the LLM gate in front of PubChem/the shared KB write.

Everything here is mocked — no real model or PubChem call — this checks the
handler's own logic: what it writes, and under what conditions it refuses to.

The handler imports IngredientVerifier/ChemicalEtl/ChemicalRepository/
is_configured locally (inside the function body, not at module import time),
so each is patched at its real source module — a patch on
`packages.jobs.handlers.X` would miss, since that name never exists as a
module-level attribute there.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-chemical-research-tests-32-bytes")

from packages.chains.ingredient_verify import IngredientVerdict, IngredientVerifier
from packages.etl.chemical import EtlOutcome
from packages.jobs import handlers as handlers_mod
from packages.jobs.registry import JobContext


class ResearchChemicalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.session = mock.Mock()
        self.addCleanup(mock.patch.stopall)

        self.admin_settings = mock.patch.object(handlers_mod, "AdminSettingRepository").start()
        self.admin_settings.return_value.get.return_value = "automatic"

        mock.patch("packages.chains.providers.is_configured", return_value=True).start()

    def _ctx(self, token: str) -> JobContext:
        return JobContext(job_id="j1", session=self.session, payload={"token": token})

    def test_rejected_when_not_a_real_ingredient(self) -> None:
        """OCR noise never reaches PubChem or the KB."""
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(is_ingredient=False, reason="not a substance"),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls:
            result = handlers_mod.research_chemical(self._ctx("Discover"))

        self.assertEqual(result["status"], "rejected")
        etl_cls.assert_not_called()

    def test_verification_unavailable_retries_rather_than_drops(self) -> None:
        """A provider outage is not a verdict that the token isn't an
        ingredient — the job must retry, not silently reject forever."""
        with mock.patch.object(IngredientVerifier, "verify", return_value=None):
            with self.assertRaises(RuntimeError):
                handlers_mod.research_chemical(self._ctx("Citric Acid"))

    def test_pubchem_match_still_works_as_before(self) -> None:
        """Existing behaviour: a real PubChem compound is unaffected by the
        new gate, just confirmed by it first."""
        outcome = EtlOutcome(chemical_id="citric_acid", created=True, synonyms_added=3, assertions_added=2)
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(is_ingredient=True, canonical_name="Citric Acid"),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls:
            etl_cls.return_value.ingest.return_value = outcome
            etl_cls.return_value.review.return_value = True
            result = handlers_mod.research_chemical(self._ctx("Citric Acid"))

        etl_cls.return_value.ingest.assert_called_once_with(
            "Citric Acid", with_evidence=True, e_number=None
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["chemical_id"], "citric_acid")

    def test_pubchem_match_also_records_the_raw_token_as_a_synonym(self) -> None:
        """ChemicalEtl.ingest() only ever records the canonical name ("Citric
        Acid") as a synonym -- never the raw token actually printed on the
        label ("330"). Without this, a bare INS/E-number that PubChem happily
        resolves still never matches on a later scan: live evidence was a
        chemical published as 'citric_acid' from token '330' that stayed
        'unresolved' on every subsequent scan because nothing linked '330'
        itself to that dossier."""
        outcome = EtlOutcome(chemical_id="citric_acid", created=True)
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(is_ingredient=True, canonical_name="Citric Acid"),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls, mock.patch(
            "packages.storage.repositories.chemicals.ChemicalRepository"
        ) as repo_cls:
            etl_cls.return_value.ingest.return_value = outcome
            etl_cls.return_value.review.return_value = True
            handlers_mod.research_chemical(self._ctx("330"))

        repo_cls.return_value.add_synonym.assert_called_once_with(
            "citric_acid", "330", kind="synonym"
        )

    def test_a_bare_e_number_token_is_passed_through_to_ingest(self) -> None:
        """A bare '627' IS the E-number by definition -- without this, a
        newly-researched additive is written with no e_number at all and
        _is_additive() in templates.py has nothing to key on, even once
        correctly identified."""
        outcome = EtlOutcome(chemical_id="disodium_guanylate", created=True)
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(is_ingredient=True, canonical_name="Disodium Guanylate"),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls:
            etl_cls.return_value.ingest.return_value = outcome
            etl_cls.return_value.review.return_value = True
            handlers_mod.research_chemical(self._ctx("627"))

        etl_cls.return_value.ingest.assert_called_once_with(
            "Disodium Guanylate", with_evidence=True, e_number="E627"
        )

    def test_a_bare_e_number_token_with_no_pubchem_match_still_gets_e_number(self) -> None:
        failed_outcome = EtlOutcome(chemical_id="some_additive", error="PubChem has no compound")
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(is_ingredient=True, canonical_name="Some Additive"),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls, mock.patch(
            "packages.storage.repositories.chemicals.ChemicalRepository"
        ) as repo_cls:
            etl_cls.return_value.ingest.return_value = failed_outcome
            etl_cls.return_value.review.return_value = True
            handlers_mod.research_chemical(self._ctx("331"))

        kwargs = repo_cls.return_value.upsert_chemical.call_args.kwargs
        self.assertEqual(kwargs["e_number"], "E331")

    def test_no_pubchem_match_writes_minimal_identified_record(self) -> None:
        """A bare category term ('natural flavouring') PubChem has no single
        compound for: still written in as identified, hazard_level unknown —
        the point of this whole feature."""
        failed_outcome = EtlOutcome(chemical_id="natural_flavouring", error="PubChem has no compound")
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(
                is_ingredient=True, canonical_name="Natural Flavouring Substances"
            ),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls, mock.patch(
            "packages.storage.repositories.chemicals.ChemicalRepository"
        ) as repo_cls:
            etl_cls.return_value.ingest.return_value = failed_outcome
            etl_cls.return_value.review.return_value = True
            result = handlers_mod.research_chemical(self._ctx("FLAVOURS"))

        repo_cls.return_value.upsert_chemical.assert_called_once()
        kwargs = repo_cls.return_value.upsert_chemical.call_args.kwargs
        self.assertEqual(kwargs["chemical_id"], "natural_flavouring")
        self.assertEqual(kwargs["review_status"], "draft")
        # No hazard_level/assertions are ever passed — this is what makes the
        # rules engine report UNKNOWN rather than inventing a verdict.
        self.assertNotIn("hazard_level", kwargs)

        repo_cls.return_value.add_synonym.assert_any_call(
            "natural_flavouring", "Natural Flavouring Substances", kind="synonym"
        )
        repo_cls.return_value.add_synonym.assert_any_call(
            "natural_flavouring", "FLAVOURS", kind="synonym"
        )

        etl_cls.return_value.review.assert_called_once_with(
            "natural_flavouring", reviewer="auto", mode="automatic"
        )
        self.assertEqual(result["status"], "published")
        self.assertEqual(result["hazard_level"], "unknown")
        self.assertEqual(result["source"], "llm_verified_no_pubchem_match")

    def test_no_pubchem_match_stays_draft_under_manual_review(self) -> None:
        self.admin_settings.return_value.get.return_value = "manual"
        failed_outcome = EtlOutcome(chemical_id="carbonated_water", error="PubChem has no compound")
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(is_ingredient=True, canonical_name="Carbonated Water"),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls, mock.patch(
            "packages.storage.repositories.chemicals.ChemicalRepository"
        ):
            etl_cls.return_value.ingest.return_value = failed_outcome
            result = handlers_mod.research_chemical(self._ctx("CARBONATED WATER"))

        etl_cls.return_value.review.assert_not_called()
        self.assertEqual(result["status"], "drafted")
        self.assertTrue(result["review_required"])

    def test_no_usable_id_at_all_is_not_found_not_a_crash(self) -> None:
        failed_outcome = EtlOutcome(chemical_id=None, error="could not derive an id")
        with mock.patch.object(
            IngredientVerifier,
            "verify",
            return_value=IngredientVerdict(is_ingredient=True, canonical_name="???"),
        ), mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls, mock.patch(
            "packages.storage.repositories.chemicals.ChemicalRepository"
        ) as repo_cls:
            etl_cls.return_value.ingest.return_value = failed_outcome
            result = handlers_mod.research_chemical(self._ctx("???"))

        repo_cls.return_value.upsert_chemical.assert_not_called()
        self.assertEqual(result["status"], "not_found")


class AutoPublishDraftsTests(unittest.TestCase):
    """A chemical drafted before automatic review existed (seed data, an
    older manual run) must not stay unverified forever once the admin
    setting is automatic — the maintenance tick sweeps the backlog."""

    def setUp(self) -> None:
        self.session = mock.Mock()
        self.addCleanup(mock.patch.stopall)
        self.admin_settings = mock.patch.object(handlers_mod, "AdminSettingRepository").start()

    def test_skips_the_sweep_under_manual_review(self) -> None:
        self.admin_settings.return_value.get.return_value = "manual"
        with mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls:
            published = handlers_mod._auto_publish_drafts(self.session)

        etl_cls.assert_not_called()
        self.assertEqual(published, 0)

    def test_publishes_every_pending_draft_under_automatic_review(self) -> None:
        self.admin_settings.return_value.get.return_value = "automatic"
        with mock.patch("packages.etl.chemical.ChemicalEtl") as etl_cls:
            etl_cls.return_value.pending_review.return_value = [
                {"chemical_id": "sugar"},
                {"chemical_id": "salt"},
            ]
            etl_cls.return_value.review.return_value = True
            published = handlers_mod._auto_publish_drafts(self.session)

        etl_cls.return_value.review.assert_any_call("sugar", reviewer="auto", mode="automatic")
        etl_cls.return_value.review.assert_any_call("salt", reviewer="auto", mode="automatic")
        self.assertEqual(published, 2)


if __name__ == "__main__":
    unittest.main()
