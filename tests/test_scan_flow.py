"""Scan flow: a barcode that no database knows must not fall through to OCR."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("JWT_SECRET", "test-secret-for-scan-flow-tests-32-bytes")

from fastapi import HTTPException

from apps.api import actions
from apps.api.security import Principal
from packages.domain.enums import ProductUnidentifiedReason
from packages.domain.models import ProductIdentity, ResolvedIngredient
from packages.product import analyzer as analyzer_mod
from packages.product.analyzer import ProductAnalyzer, _apply_hint

BARCODE = "8901234567890"
PANEL = "Ingredients: Sugar, Palm Oil, Tartrazine"


def barcode_found(code: str = BARCODE):
    return SimpleNamespace(
        found=True, barcode=code, gtin14="0" + code, symbology="EAN13", confidence=0.99,
        saw_non_retail_symbol=False, rejected_symbols=[],
    )


def barcode_missing(non_retail: bool = False):
    return SimpleNamespace(
        found=False, barcode=None, gtin14=None, symbology=None, confidence=0.0,
        saw_non_retail_symbol=non_retail, rejected_symbols=["QRCode"] if non_retail else [],
    )


def off_record(*, found: bool, ingredients: str | None = None, name: str | None = None):
    return SimpleNamespace(
        found=found, name=name, brand="Acme" if found else None, category=None, quantity=None,
        image_url=None, product_class="food", ingredients_text=ingredients, source="off",
        confidence=0.9, fetched_at=None, has_ingredients=bool(ingredients),
    )


class IdentifyTests(unittest.TestCase):
    """`_identify` with the scanner, the product tables and OCR all simulated."""

    def setUp(self) -> None:
        self.analyzer = ProductAnalyzer(mock.Mock(), user_id="u1")
        self.analyzer.products = mock.Mock()
        self.analyzer.products.by_barcode.return_value = None
        self.analyzer.products.upsert.return_value = "pid"
        self.ocr_calls = 0

        def read_many(images):
            self.ocr_calls += 1
            return [SimpleNamespace(text=PANEL, cached=False, error=None, ok=True)]

        self.analyzer.ocr = mock.Mock()
        self.analyzer.ocr.read_many.side_effect = read_many
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(analyzer_mod, "stitch", lambda results: " ".join(r.text for r in results)).start()
        mock.patch.object(analyzer_mod.barcode_mod, "backend_available", return_value=True).start()
        self.scan = mock.patch.object(analyzer_mod.barcode_mod, "scan").start()
        self.lookup = mock.patch("packages.connectors.openfacts.OpenFactsConnector.lookup").start()

    def identify(self, **kwargs):
        trace = analyzer_mod.AnalysisTrace()
        result = self.analyzer._identify([b"image"], trace, None, **kwargs)
        return result, trace

    # -- the reported bug -------------------------------------------------

    def test_barcode_not_in_any_database_does_not_run_ocr(self) -> None:
        self.scan.return_value = barcode_found()
        self.lookup.return_value = off_record(found=False)
        (identity, text, _), trace = self.identify()
        self.assertEqual(self.ocr_calls, 0)
        self.assertEqual(text, "")
        self.assertEqual(identity.barcode, BARCODE)
        self.assertIsNone(trace.identified_via)

    def test_product_known_by_name_but_without_ingredients_does_not_run_ocr(self) -> None:
        self.scan.return_value = barcode_found()
        self.lookup.return_value = off_record(found=True, ingredients=None, name="Choco Bar")
        (identity, text, _), _ = self.identify()
        self.assertEqual(self.ocr_calls, 0)
        self.assertEqual(text, "")
        self.assertEqual(identity.name, "Choco Bar")

    def test_locally_cached_product_without_ingredients_does_not_run_ocr(self) -> None:
        self.scan.return_value = barcode_found()
        self.analyzer.products.by_barcode.return_value = {
            "product_id": "p1", "barcode": BARCODE, "name": "Choco Bar", "ingredients_text": "",
        }
        (_, text, _), _ = self.identify()
        self.assertEqual(self.ocr_calls, 0)
        self.assertEqual(text, "")

    # -- behaviour that must not change -----------------------------------

    def test_product_with_ingredients_is_identified_by_barcode_without_ocr(self) -> None:
        self.scan.return_value = barcode_found()
        self.lookup.return_value = off_record(found=True, ingredients=PANEL, name="Choco Bar")
        (identity, text, _), trace = self.identify()
        self.assertEqual(self.ocr_calls, 0)
        self.assertEqual(text, PANEL)
        self.assertEqual(trace.identified_via, "barcode")

    def test_barcode_mode_does_not_fall_back_to_ocr_when_no_barcode_decodes(self) -> None:
        # Barcode mode (label_scan=False, the default) stays barcode-only:
        # OCR-ing whatever else is in frame — front of pack, marketing copy,
        # a barcode digit string — produced nonsense ingredients instead of a
        # clean "not found" (seen live: an Amul tub photographed in Barcode
        # mode, no barcode in frame, OCR'd the marketing copy and reported
        # "Tru"/"Real"/"Ice" as identified ingredients).
        self.scan.return_value = barcode_missing()
        (identity, text, _), trace = self.identify()
        self.assertEqual(self.ocr_calls, 0)
        self.assertEqual(text, "")
        self.assertIsNone(identity)
        self.assertIsNone(trace.identified_via)

    def test_a_non_retail_symbol_in_barcode_mode_does_not_fall_back_to_ocr(self) -> None:
        # A QR code on a document or label is not a product barcode; barcode
        # mode must not OCR whatever else is in the photo either way.
        self.scan.return_value = barcode_missing(non_retail=True)
        (_, text, _), _ = self.identify()
        self.assertEqual(self.ocr_calls, 0)
        self.assertEqual(text, "")

    def test_label_scan_still_reads_ocr_when_no_barcode_decodes(self) -> None:
        # The dedicated label-photo flow is unaffected: OCR still runs when
        # the user is deliberately photographing a label (label_scan=True).
        self.scan.return_value = barcode_missing()
        (identity, text, _), trace = self.identify(label_scan=True)
        self.assertEqual(self.ocr_calls, 1)
        self.assertEqual(text, PANEL)
        self.assertEqual(trace.identified_via, "ocr")

    # -- the follow-up: the user photographs the label --------------------

    def test_label_scan_never_decodes_the_barcode_even_when_the_photo_shows_one(self) -> None:
        # The two modes are mutually exclusive, not a fallback chain: a
        # barcode that happens to also be readable in a label photo must not
        # silently swap in a database record and skip OCR — that defeats the
        # entire point of the user deliberately photographing the label.
        self.scan.return_value = barcode_found()
        (identity, text, _), trace = self.identify(label_scan=True)
        self.scan.assert_not_called()
        self.assertEqual(self.ocr_calls, 1)
        self.assertEqual(text, PANEL)
        self.assertEqual(trace.identified_via, "ocr")
        self.assertIsNone(identity)

    def test_label_scan_does_not_look_up_the_database_even_with_a_barcode_hint(self) -> None:
        self.scan.return_value = barcode_found()
        self.lookup.return_value = off_record(found=True, ingredients=PANEL, name="Choco Bar")
        (identity, text, _), trace = self.identify(label_scan=True)
        self.analyzer.products.by_barcode.assert_not_called()
        self.lookup.assert_not_called()
        self.assertEqual(self.ocr_calls, 1)
        self.assertEqual(text, PANEL)
        self.assertEqual(trace.identified_via, "ocr")


class AnalyzeTests(unittest.TestCase):
    """The outcome the app sees, end to end through `analyze`."""

    def setUp(self) -> None:
        self.analyzer = ProductAnalyzer(mock.Mock(), user_id="u1")
        self.analyzer.products = mock.Mock()
        self.analyzer.products.by_barcode.return_value = None
        self.analyzer.ocr = mock.Mock()
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(analyzer_mod.barcode_mod, "backend_available", return_value=True).start()
        mock.patch.object(analyzer_mod.barcode_mod, "scan", return_value=barcode_found()).start()
        mock.patch(
            "packages.connectors.openfacts.OpenFactsConnector.lookup",
            return_value=off_record(found=False),
        ).start()

    def test_unknown_barcode_returns_unlisted_product_with_the_barcode(self) -> None:
        analysis, _ = self.analyzer.analyze([b"image"])
        self.assertEqual(analysis.unidentified_reason, ProductUnidentifiedReason.UNLISTED_PRODUCT)
        self.assertEqual(analysis.identity.barcode, BARCODE)
        self.assertEqual(analysis.ingredients, [])
        self.analyzer.ocr.read_many.assert_not_called()

    def test_no_barcode_decoded_in_barcode_mode_returns_barcode_not_found(self) -> None:
        with mock.patch.object(analyzer_mod.barcode_mod, "scan", return_value=barcode_missing()):
            analysis, _ = self.analyzer.analyze([b"image"])
        self.assertEqual(analysis.unidentified_reason, ProductUnidentifiedReason.BARCODE_NOT_FOUND)
        self.assertIsNone(analysis.identity)
        self.assertEqual(analysis.ingredients, [])
        self.analyzer.ocr.read_many.assert_not_called()

    def test_no_ocr_text_is_ever_analysed_for_a_barcode_only_photo(self) -> None:
        self.analyzer.ocr.read_many.return_value = [
            SimpleNamespace(text="8901234567890 ||| 0 1", cached=False, error=None, ok=True)
        ]
        analysis, _ = self.analyzer.analyze([b"image"])
        self.assertEqual(analysis.ingredients, [])
        self.assertIsNone(analysis.identified_via)

    def test_label_scan_runs_the_full_pipeline_from_ocr_text(self) -> None:
        """With the barcode out of the way (see IdentifyTests above), OCR
        text must still flow all the way through parsing, resolution and
        research-enqueueing exactly like any other ingredients_text source —
        the rest of `analyze()` doesn't know or care where the text came
        from."""
        self.analyzer.ocr.read_many.return_value = [
            SimpleNamespace(text=PANEL, cached=False, error=None, ok=True)
        ]
        self.analyzer.resolver = mock.Mock()
        self.analyzer.resolver.resolve_panel.side_effect = lambda tokens: [
            ResolvedIngredient(raw_token=t.text, position=i) for i, t in enumerate(tokens)
        ]
        self.analyzer.jobs = mock.Mock()
        self.analyzer.jobs.enqueue.return_value = "job-id"

        analysis, _ = self.analyzer.analyze([b"image"], label_scan=True)

        analyzer_mod.barcode_mod.scan.assert_not_called()
        self.assertEqual(analysis.identified_via, "ocr")

        parsed_tokens = self.analyzer.resolver.resolve_panel.call_args.args[0]
        self.assertEqual([t.text for t in parsed_tokens], ["Sugar", "Palm Oil", "Tartrazine"])
        self.assertEqual(len(analysis.ingredients), 3)
        self.assertTrue(all(not i.resolved for i in analysis.ingredients))
        self.assertEqual(self.analyzer.jobs.enqueue.call_count, 4)  # 3 research + 1 parent


class EnqueueResearchTests(unittest.TestCase):
    """A large unresolved panel must not be truncated: cost of a research
    job is not a concern, and a silent cap stranded anything past the Nth
    unresolved token forever (every rescan re-derives the same leftovers)."""

    def test_every_unresolved_ingredient_is_enqueued_not_just_the_first_ten(self) -> None:
        analyzer = ProductAnalyzer(mock.Mock(), user_id="u1")
        analyzer.jobs = mock.Mock()
        analyzer.jobs.enqueue.return_value = "job-id"

        unresolved = [
            ResolvedIngredient(raw_token=f"Ingredient {i}", position=i)
            for i in range(15)
        ]
        analyzer._enqueue_research(
            unresolved,
            attachment_ids=["a1"],
            context=None,
            scan_id="s1",
            product_class="food",
        )

        research_calls = [
            call
            for call in analyzer.jobs.enqueue.call_args_list
            if call.kwargs.get("job_type") == analyzer_mod.JobType.CHEMICAL_RESEARCH
        ]
        self.assertEqual(len(research_calls), 15)


class HintTests(unittest.TestCase):
    def test_hint_fills_gaps_only(self) -> None:
        known = ProductIdentity(barcode=BARCODE, name="From Database")
        merged = _apply_hint(known, {"barcode": "123456", "product_name": "Typed", "brand": "TypedBrand"})
        self.assertEqual((merged.barcode, merged.name, merged.brand), (BARCODE, "From Database", "TypedBrand"))

    def test_hint_creates_an_identity_when_there_is_none(self) -> None:
        made = _apply_hint(None, {"barcode": BARCODE, "product_name": "Choco Bar", "brand": "Acme"})
        self.assertEqual((made.barcode, made.name, made.brand, made.source), (BARCODE, "Choco Bar", "Acme", "user"))

    def test_bad_or_empty_hints_are_ignored(self) -> None:
        self.assertIsNone(_apply_hint(None, {"barcode": "abc", "product_name": "  "}))
        self.assertIsNone(_apply_hint(None, None))
        self.assertIsNone(_apply_hint(None, "not a dict"))
        identity = ProductIdentity(name="X")
        self.assertIs(_apply_hint(identity, {}), identity)

    def test_hint_values_are_length_capped(self) -> None:
        made = _apply_hint(None, {"product_name": "x" * 1000, "brand": "y" * 1000})
        self.assertEqual((len(made.name), len(made.brand)), (255, 191))


class ScanActionTests(unittest.TestCase):
    PRINCIPAL = Principal(user_id="u1")

    def _scan(self, body: dict, chat_result: dict):
        with mock.patch.object(actions, "handle_chat", return_value=chat_result) as chat, mock.patch.object(
            actions, "_complete_scan_jobs", side_effect=lambda result, *_: result
        ):
            result = actions.handle_scan({"scan_type": "product", **body}, self.PRINCIPAL, mock.Mock())
        return result, chat

    @staticmethod
    def _unlisted():
        return {"payload": {"blocks": [{
            "block_id": "product_unidentified_1", "type": "product_unidentified",
            "data": {"reason": "unlisted_product", "action": "photograph_ingredient_panel"},
        }]}}

    def test_not_found_response_tells_the_app_what_to_do_next(self) -> None:
        result, _ = self._scan({}, self._unlisted())
        self.assertFalse(result["product_found"])
        self.assertEqual(result["verdict"], "unidentified")
        self.assertEqual(result["reason"], "unlisted_product")
        self.assertEqual(result["next_action"], "photograph_ingredient_panel")

    def test_a_found_product_is_marked_found(self) -> None:
        chat = {"payload": {"blocks": [{"block_id": "verdict_1", "data": {"verdict": "Generally suitable", "reason": "ok"}}]}}
        result, _ = self._scan({}, chat)
        self.assertTrue(result["product_found"])
        self.assertNotIn("next_action", result)

    def test_label_scan_hint_is_passed_to_the_analyzer(self) -> None:
        _, chat = self._scan(
            {"label_scan": True, "barcode": BARCODE, "product_name": " Choco Bar ", "brand": "Acme"},
            self._unlisted(),
        )
        hints = chat.call_args.args[0]["client_hints"]
        self.assertTrue(hints["label_scan"])
        self.assertEqual(hints["hint"], {"barcode": BARCODE, "product_name": "Choco Bar", "brand": "Acme"})

    def test_label_scan_flag_may_arrive_as_a_multipart_string(self) -> None:
        _, chat = self._scan({"label_scan": "true", "barcode": BARCODE}, self._unlisted())
        self.assertTrue(chat.call_args.args[0]["client_hints"]["label_scan"])

    def test_without_the_flag_typed_details_are_ignored(self) -> None:
        _, chat = self._scan({"barcode": BARCODE, "product_name": "X"}, self._unlisted())
        self.assertNotIn("label_scan", chat.call_args.args[0]["client_hints"])

    def test_an_invalid_barcode_in_a_label_scan_is_a_400(self) -> None:
        for bad in ("abc", "123", "1" * 20, "12 34 56 78"):
            with self.assertRaises(HTTPException, msg=bad) as ctx:
                self._scan({"label_scan": True, "barcode": bad}, self._unlisted())
            self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
