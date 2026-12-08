"""Product analysis orchestration (arch.md 8.1).

    capture -> decode barcode -> identify product -> OCR label ->
    parse + normalise -> Chemical KB lookup -> hazard rules ->
    personal risk -> structured verdict

The change that matters: **the runtime path touches zero external toxicology
APIs.** Where the old `app.py` fanned out to 6 upstream APIs plus an LLM call
per ingredient inside the HTTP request (~90 calls per scan), this does a small
number of batched local queries. Unknown ingredients enqueue a research job and
the response says so, rather than blocking the turn.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy.orm import Session

from packages.domain.enums import (
    JobType,
    ProductUnidentifiedReason,
    ResolutionMethod,
    Verdict,
)
from packages.domain.models import (
    HazardFinding,
    ProductAnalysis,
    ProductIdentity,
    ResolvedIngredient,
    UserContext,
)
from packages.product import barcode as barcode_mod
from packages.product.ocr import OcrService, extract_ingredient_panel, stitch
from packages.product.parser import ParsedPanel, parse_panel
from packages.product.personal import PersonalRiskMatcher
from packages.product.resolver import IngredientResolver
from packages.product.rules import HazardRulesEngine
from packages.storage.repositories.chemicals import ChemicalRepository
from packages.storage.repositories.jobs import JobRepository
from packages.storage.repositories.products import ProductRepository

logger = logging.getLogger(__name__)

# Class of product decides how the same chemical is graded (arch.md 8.5).
DEFAULT_PRODUCT_CLASS = "cosmetic"


@dataclass
class AnalysisTrace:
    """Where the time went. Surfaced under debug, and the thing to watch when
    the p95 scan-latency target is the gate on cutting over."""

    barcode_ms: float = 0.0
    identify_ms: float = 0.0
    ocr_ms: float = 0.0
    cleanup_ms: float = 0.0
    parse_ms: float = 0.0
    resolve_ms: float = 0.0
    rules_ms: float = 0.0
    external_calls: int = 0
    identified_via: Optional[str] = None
    ocr_cache_hits: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def total_ms(self) -> float:
        return round(
            self.barcode_ms + self.identify_ms + self.ocr_ms + self.cleanup_ms
            + self.parse_ms + self.resolve_ms + self.rules_ms,
            2,
        )


class ProductAnalyzer:
    def __init__(
        self,
        session: Session,
        *,
        user_id: Optional[str] = None,
        jurisdiction: str = "IN",
    ) -> None:
        self.session = session
        self.user_id = user_id
        self.jurisdiction = jurisdiction
        self.products = ProductRepository(session)
        self.chemicals = ChemicalRepository(session)
        self.ocr = OcrService(session)
        self.resolver = IngredientResolver(session)
        self.jobs = JobRepository(session)

    def analyze(
        self,
        images: list[bytes],
        *,
        context: Optional[UserContext] = None,
        product_class: Optional[str] = None,
        attachment_ids: Optional[list[str]] = None,
        scan_id: Optional[str] = None,
        enqueue_research: bool = True,
        label_scan: bool = False,
        hint: Optional[dict[str, Any]] = None,
        barcode: Optional[str] = None,
    ) -> tuple[ProductAnalysis, AnalysisTrace]:
        """`barcode` analyses a known product with no photo at all — the user
        picked it from search. Ignored when images are supplied.

        `label_scan` is the user photographing a label *on purpose* — the
        follow-up to a "product not found" answer. Only then is OCR allowed on
        a photo whose barcode was read but is in no database. `hint` carries
        what the user typed (barcode, product_name, brand) for that product.
        """
        trace = AnalysisTrace()
        analysis = ProductAnalysis()

        barcode = barcode if isinstance(barcode, str) and _BARCODE_RE.match(barcode.strip()) else None
        if barcode:
            barcode = barcode.strip()
        if not images and not barcode:
            analysis.unidentified_reason = ProductUnidentifiedReason.UNREADABLE
            trace.notes.append("no images supplied")
            self._log_trace(trace)
            return analysis, trace

        identity, ingredients_text, resolved_class = self._identify(
            images, trace, product_class, label_scan=label_scan, barcode=barcode
        )
        if label_scan:
            identity = _apply_hint(identity, hint)
        analysis.identity = identity
        analysis.identified_via = trace.identified_via

        logger.info(
            "scan input: images=%d barcode=%r label_scan=%s identified_via=%s "
            "identity=%r raw_text_chars=%d raw_text=%r",
            len(images),
            barcode,
            label_scan,
            trace.identified_via,
            (identity.name if identity else None),
            len(ingredients_text or ""),
            (ingredients_text or "")[:1500],
        )

        if not ingredients_text:
            analysis.unidentified_reason = self._failure_reason(identity, trace, label_scan=label_scan)
            self._log_trace(trace)
            return analysis, trace

        # -- cleanup ---------------------------------------------------------
        # Runs on both sources alike: OCR picks up whatever else was in frame,
        # and a database record's ingredients_text is sometimes copied
        # verbatim from a source that included extra prose too. Best-effort —
        # the parser below runs on the original text unchanged if this fails.
        started = time.perf_counter()
        from packages.chains.ingredient_cleanup import IngredientTextCleaner
        from packages.chains.providers import is_configured as _llm_configured

        if _llm_configured():
            cleaned = IngredientTextCleaner().clean(ingredients_text)
            trace.cleanup_ms = round((time.perf_counter() - started) * 1000, 2)
            # `None` means the cleaner didn't run at all (nothing to compare,
            # keep the original text); `""` is a confident "no ingredient
            # list is present in this text" verdict and must not fall back
            # to the original — that original is exactly the
            # nutrition-facts/marketing noise the cleaner was asked to
            # recognise as not-an-ingredient-list, and parsing it anyway
            # reports things like "Energy", "492", "Protein" as ingredients.
            if cleaned is not None and cleaned != ingredients_text:
                logger.info(
                    "scan cleanup: before_chars=%d after_chars=%d before=%r after=%r",
                    len(ingredients_text), len(cleaned), ingredients_text[:800], cleaned[:800],
                )
                ingredients_text = cleaned

        # -- parse ---------------------------------------------------------
        started = time.perf_counter()
        panel_text, had_header = extract_ingredient_panel(ingredients_text)
        parsed: ParsedPanel = parse_panel(panel_text, had_header=had_header)
        trace.parse_ms = round((time.perf_counter() - started) * 1000, 2)

        logger.info(
            "scan panel: had_header=%s panel_chars=%d panel_text=%r token_count=%d tokens=%r",
            had_header,
            len(panel_text),
            panel_text[:1500],
            len(parsed.tokens),
            [t.text for t in parsed.tokens],
        )

        if not parsed.tokens:
            analysis.unidentified_reason = self._failure_reason(identity, trace, label_scan=label_scan)
            trace.notes.append("panel produced no usable tokens")
            self._log_trace(trace)
            return analysis, trace

        # -- resolve -------------------------------------------------------
        started = time.perf_counter()
        analysis.ingredients = self.resolver.resolve_panel(parsed.tokens)
        trace.resolve_ms = round((time.perf_counter() - started) * 1000, 2)

        logger.info(
            "scan resolve: %d/%d resolved -- %s",
            sum(1 for i in analysis.ingredients if i.resolved),
            len(analysis.ingredients),
            [
                {
                    "raw": i.raw_token,
                    "resolved_to": i.display_name,
                    "method": str(i.resolution_method.value),
                    "chemical_id": i.chemical_id,
                }
                for i in analysis.ingredients
            ],
        )

        # -- assess --------------------------------------------------------
        started = time.perf_counter()
        analysis.hazards = self._assess(analysis.ingredients, resolved_class)

        matcher = PersonalRiskMatcher(
            context, cross_reactants=self._cross_reactants(context)
        )
        assessment = matcher.assess(analysis.ingredients, analysis.hazards)
        analysis.personal_flags = assessment.flags
        analysis.verdict = assessment.verdict
        analysis.verdict_reason = assessment.verdict_reason
        trace.rules_ms = round((time.perf_counter() - started) * 1000, 2)

        logger.info(
            "scan verdict: %s (%s) hazards=%s personal_flags=%d",
            str(analysis.verdict.value),
            analysis.verdict_reason,
            {h.chemical_id: str(h.hazard_level.value) for h in analysis.hazards},
            len(analysis.personal_flags),
        )

        # -- unknowns become jobs, not a blocked turn (arch.md 8.4) --------
        unresolved = [i for i in analysis.ingredients if not i.resolved]
        if unresolved and enqueue_research:
            analysis.pending_chemical_ids = [i.raw_token for i in unresolved]
            analysis.pending_job_ids = self._enqueue_research(
                unresolved,
                attachment_ids=attachment_ids or [],
                context=context,
                scan_id=scan_id,
                product_class=resolved_class,
                label_scan=label_scan,
                hint=hint,
                barcode=None if images else barcode,
            )
            logger.info(
                "scan research: %d unresolved -- %d job(s) enqueued (parent=%s)",
                len(unresolved),
                max(0, len(analysis.pending_job_ids) - 1),
                analysis.pending_job_ids[-1] if analysis.pending_job_ids else None,
            )

        from packages.config import get_settings

        analysis.kb_version = get_settings().kb_version
        self._log_trace(trace)
        return analysis, trace

    @staticmethod
    def _log_trace(trace: "AnalysisTrace") -> None:
        logger.info(
            "scan trace: barcode=%.0fms identify=%.0fms ocr=%.0fms cleanup=%.0fms "
            "parse=%.0fms resolve=%.0fms rules=%.0fms total=%.0fms external_calls=%d "
            "ocr_cache_hits=%d identified_via=%s notes=%s",
            trace.barcode_ms,
            trace.identify_ms,
            trace.ocr_ms,
            trace.cleanup_ms,
            trace.parse_ms,
            trace.resolve_ms,
            trace.rules_ms,
            trace.total_ms,
            trace.external_calls,
            trace.ocr_cache_hits,
            trace.identified_via,
            trace.notes,
        )

    # -- identification ---------------------------------------------------

    def _identify(
        self,
        images: list[bytes],
        trace: AnalysisTrace,
        product_class: Optional[str],
        label_scan: bool = False,
        barcode: Optional[str] = None,
    ) -> tuple[Optional[ProductIdentity], str, str]:
        """Returns (identity, ingredients_text, product_class).

        The two modes are mutually exclusive, not a fallback chain: Barcode
        mode never touches OCR, however the decode or the database lookup
        goes; a label scan never touches the barcode pipeline, however
        promising a barcode in the photo looks. A decoded barcode that
        happens to also be readable in a label photo must not silently swap
        in a cached/upstream database record and skip OCR — that defeats the
        entire point of the user deliberately photographing the label.
        `identity.barcode` for a label scan comes from `hint` instead (the
        barcode the client already has from the first response), applied by
        the caller via `_apply_hint()`.
        """
        resolved_class = product_class or DEFAULT_PRODUCT_CLASS

        # 1. barcode — decoded from the photo, or given directly when the user
        #    picked a product from search and there is no photo at all. Never
        #    attempted at all for a label scan: see the docstring above.
        started = time.perf_counter()
        if label_scan:
            scan = barcode_mod.BarcodeResult()
            trace.notes.append("label scan: barcode decode skipped by design")
        elif images:
            scan = barcode_mod.scan(images)
        elif barcode:
            digits = barcode_mod.normalise_payload(barcode)
            scan = barcode_mod.BarcodeResult(
                barcode=digits, gtin14=barcode_mod.to_gtin14(digits), symbology="lookup", confidence=1.0
            )
        else:
            scan = barcode_mod.BarcodeResult()
        trace.barcode_ms = round((time.perf_counter() - started) * 1000, 2)

        if images and not label_scan and not barcode_mod.backend_available():
            trace.notes.append(f"barcode backend unavailable: {barcode_mod.backend_error()}")

        identity: Optional[ProductIdentity] = None
        ingredients_text = ""

        if scan.found:
            started = time.perf_counter()
            candidates = [c for c in (scan.barcode, scan.gtin14) if c]

            # 2a. local table first — a repeat scan never leaves the box
            cached = self.products.by_barcode(candidates)
            if cached:
                identity = ProductRepository.to_identity(cached)
                ingredients_text = cached.get("ingredients_text") or ""
                resolved_class = cached.get("product_class") or resolved_class
                trace.notes.append("product served from local cache")
                if ingredients_text.strip():
                    trace.identified_via = "barcode"
            else:
                # 2b. upstream cascade
                from packages.connectors.openfacts import OpenFactsConnector

                record = OpenFactsConnector().lookup(scan.barcode)
                trace.external_calls += 1

                if record.found:
                    resolved_class = record.product_class or resolved_class
                    product_id = self.products.upsert(
                        barcode=scan.barcode,
                        barcode_format=scan.symbology,
                        name=record.name,
                        brand=record.brand,
                        category=record.category,
                        quantity=record.quantity,
                        image_url=record.image_url,
                        product_class=resolved_class,
                        ingredients_text=record.ingredients_text,
                        source=record.source,
                        confidence=record.confidence,
                    )
                    identity = ProductIdentity(
                        product_id=product_id,
                        barcode=scan.barcode,
                        barcode_format=scan.symbology,
                        name=record.name,
                        brand=record.brand,
                        category=record.category,
                        quantity=record.quantity,
                        image_url=record.image_url,
                        source=record.source,
                        confidence=record.confidence,
                        fetched_at=record.fetched_at,
                    )
                    ingredients_text = record.ingredients_text or ""
                    if ingredients_text.strip():
                        trace.identified_via = "barcode"
                else:
                    identity = ProductIdentity(
                        barcode=scan.barcode,
                        barcode_format=scan.symbology,
                        confidence=scan.confidence,
                    )
                    trace.notes.append("barcode read but product not in any database")

            trace.identify_ms = round((time.perf_counter() - started) * 1000, 2)

        elif scan.saw_non_retail_symbol:
            trace.notes.append(f"non-retail symbol(s): {', '.join(scan.rejected_symbols)}")

        # 3. OCR — only for a deliberate label photo (label_scan=True). A
        #    barcode-mode scan stays barcode-only: if the photo doesn't
        #    decode to a barcode at all, or the database has no panel for
        #    the one that does, OCR-ing whatever else is in frame (the
        #    front of the pack, marketing copy, a barcode digit string)
        #    produces nonsense ingredients instead of a clean "not found".
        if not ingredients_text.strip() and not label_scan:
            if scan.found:
                trace.notes.append("barcode read but product has no ingredient list on record; OCR skipped")
            else:
                trace.notes.append("no barcode decoded from the photo; barcode-only scan, OCR skipped")
        elif not ingredients_text.strip():
            started = time.perf_counter()
            results = self.ocr.read_many(images)
            trace.ocr_ms = round((time.perf_counter() - started) * 1000, 2)
            trace.ocr_cache_hits = sum(1 for r in results if r.cached)
            trace.external_calls += sum(1 for r in results if not r.cached)

            ingredients_text = stitch(results)
            if ingredients_text:
                trace.identified_via = "ocr"
            if not ingredients_text:
                errors = [r.error for r in results if r.error]
                if errors:
                    trace.notes.append(f"ocr failed: {errors[0]}")

        return identity, ingredients_text, resolved_class

    def _failure_reason(
        self,
        identity: Optional[ProductIdentity],
        trace: AnalysisTrace,
        *,
        label_scan: bool = False,
    ) -> ProductUnidentifiedReason:
        """arch.md 8.7 keeps these subtypes distinct because the user's next action differs."""
        if any("non-retail symbol" in note for note in trace.notes):
            return ProductUnidentifiedReason.NON_RETAIL_SYMBOL
        if identity is not None and identity.barcode:
            return ProductUnidentifiedReason.UNLISTED_PRODUCT
        if not label_scan:
            # Barcode mode, no barcode decoded at all: not the same claim as
            # UNLISTED_PRODUCT (which says a barcode WAS read), and framed
            # without blaming the photo — the fix is switching to a label
            # photo, not retaking this one.
            return ProductUnidentifiedReason.BARCODE_NOT_FOUND
        return ProductUnidentifiedReason.UNREADABLE

    # -- assessment -------------------------------------------------------

    def _assess(
        self, ingredients: list[ResolvedIngredient], product_class: str
    ) -> list[HazardFinding]:
        resolved_ids = [i.chemical_id for i in ingredients if i.chemical_id]
        if not resolved_ids:
            return []

        # Three batched queries for the whole panel, regardless of its length.
        dossiers = self.chemicals.get_many(resolved_ids)
        assertions = self.chemicals.assertions_for(
            resolved_ids, jurisdiction=self.jurisdiction, product_class=product_class
        )
        evidence = self.chemicals.evidence_for(resolved_ids)

        engine = HazardRulesEngine(
            self.chemicals.active_rules(
                product_class=product_class, jurisdiction=self.jurisdiction
            ),
            jurisdiction=self.jurisdiction,
            product_class=product_class,
        )

        findings: list[HazardFinding] = []
        for ingredient in ingredients:
            if not ingredient.chemical_id:
                continue
            findings.append(
                engine.assess(
                    ingredient,
                    dossiers.get(ingredient.chemical_id, {}),
                    assertions.get(ingredient.chemical_id, []),
                    evidence.get(ingredient.chemical_id, []),
                    total_ingredients=len(ingredients),
                )
            )
        return findings

    def _cross_reactants(self, context: Optional[UserContext]) -> dict[str, list[dict[str, Any]]]:
        if context is None or not context.medical.allergies:
            return {}
        keys = [a.lower().strip() for a in context.medical.allergies if a]
        return self.chemicals.cross_reactants(keys)

    def _enqueue_research(
        self,
        unresolved: list[ResolvedIngredient],
        *,
        attachment_ids: list[str],
        context: Optional[UserContext],
        scan_id: Optional[str],
        product_class: str,
        label_scan: bool = False,
        hint: Optional[dict[str, Any]] = None,
        barcode: Optional[str] = None,
    ) -> list[str]:
        # No cap: cost of a research job is not a concern here, and capping
        # silently stranded anything past the Nth unresolved token forever —
        # a 23-ingredient panel with 20 unresolved only ever got the first 10
        # researched, no matter how many times it was rescanned, since each
        # scan re-derives the same priority order over the same leftovers.
        job_ids: list[str] = []
        for ingredient in _research_priority(unresolved):
            token = ingredient.raw_token.strip()
            if not token:
                continue
            # Idempotent on the token: ten users scanning the same unlisted
            # product enqueue one research job, not ten.
            job_ids.append(
                self.jobs.enqueue(
                    job_type=JobType.CHEMICAL_RESEARCH,
                    payload={"token": token},
                    user_id=self.user_id,
                    priority=200,
                    idempotency_key=f"chem:{token.lower()[:150]}",
                    # A prior "rejected"/"not_found" verdict is the verifier
                    # or ETL coming up empty, not proof the token isn't a real
                    # ingredient — worth another look on a later scan rather
                    # than stuck forever on one early miss.
                    retry_if_result_status={"rejected", "not_found"},
                )
            )

        if not job_ids:
            return []

        parent_id = self.jobs.enqueue(
            job_type=JobType.PRODUCT_SCAN,
            payload={
                "attachment_ids": attachment_ids,
                "user_id": self.user_id,
                "scan_type": "product",
                "jurisdiction": self.jurisdiction,
                "product_class": product_class,
                "scan_id": scan_id,
                "label_scan": label_scan,
                "hint": hint if label_scan else None,
                "barcode": barcode,
                "context": context.model_dump(mode="json") if context else None,
            },
            user_id=self.user_id,
            priority=180,
        )
        for child_id in job_ids:
            self.jobs.add_dependency(parent_id, child_id)
        return [parent_id]


_BARCODE_RE = re.compile(r"^\d{6,14}$")


def _apply_hint(
    identity: Optional[ProductIdentity], hint: Optional[dict[str, Any]]
) -> Optional[ProductIdentity]:
    """Fold what the user typed into the identity of a label scan.

    Only fills gaps — a barcode or name that a database supplied wins over the
    user's text — and re-validates, because the same hint also arrives through
    a job payload that a caller can write.
    """
    if not isinstance(hint, dict):
        return identity

    values: dict[str, str] = {}
    for key, limit in (("barcode", 32), ("product_name", 255), ("brand", 191)):
        raw = hint.get(key)
        if isinstance(raw, str) and raw.strip():
            values[key] = raw.strip()[:limit]
    if "barcode" in values and not _BARCODE_RE.match(values["barcode"]):
        del values["barcode"]
    if not values:
        return identity

    if identity is None:
        return ProductIdentity(
            barcode=values.get("barcode"),
            name=values.get("product_name"),
            brand=values.get("brand"),
            source="user",
        )
    return identity.model_copy(
        update={
            "barcode": identity.barcode or values.get("barcode"),
            "name": identity.name or values.get("product_name"),
            "brand": identity.brand or values.get("brand"),
        }
    )


# Ingredient panels are ordered by weight, so the first entries are bulk
# (sugar, water, flour) and the last are the additives — colours, preservatives,
# fragrance allergens. That is the exact inverse of how interesting they are to
# a hazard scanner.
#
# Taking the first N unresolved tokens therefore spent the whole research
# budget on "sugar" and "corn syrup" while Red #40, Tartrazine, Sunset Yellow
# and Brilliant Blue — the four ingredients on that pack that actually carry
# regulatory warnings — were never looked up at all.

# Colour indices, E-numbers, CI numbers, FD&C names: near-certain additives.
_ADDITIVE_PATTERN = re.compile(
    r"(#\s*\d|\bE\s?\d{3}\b|\bci\s*\d{4,5}\b|\bfd&?c\b|\bred\b|\byellow\b|\bblue\b|\bgreen\b"
    r"|\blake\b|\bdye\b|\bcolou?r\b|\btartrazine\b|\bcarmine\b"
    r"|\bparaben\b|\bbenzoate\b|\bsorbate\b|\bsulph?ite\b|\bnitrite\b|\bnitrate\b|\bbht\b|\bbha\b"
    r"|\bglutamate\b|\bmsg\b|\baspartame\b|\bsucralose\b|\bsaccharin\b|\bacesulfame\b"
    r"|\bedta\b|\bphthalate\b|\btriclosan\b|\bformaldehyde\b)",
    re.IGNORECASE,
)

# Bulk foodstuffs and category words. Worth researching eventually, but they
# are rarely the reason a product is unsafe, and several are not single
# compounds at all so PubChem cannot resolve them.
_BULK_PATTERN = re.compile(
    r"^(sugar|salt|water|aqua|corn syrup|glucose|fructose|sucrose|flour|wheat flour|starch|"
    r"modified food starch|milk|cream|butter|egg|eggs|oil|palm oil|vegetable oil|"
    r"natural and artificial flavou?rs?|natural flavou?rs?|artificial flavou?rs?|"
    r"artificial colou?r|spices?|yeast|honey|cocoa|dextrin|maltodextrin)$",
    re.IGNORECASE,
)


def _research_priority(unresolved: list[ResolvedIngredient]) -> list[ResolvedIngredient]:
    """Order unresolved tokens by how likely they are to matter.

    Stable within a band, so panel order still breaks ties and the result is
    deterministic — which matters because the same product must enqueue the
    same jobs every time for the idempotency keys to collapse.
    """

    def rank(item: ResolvedIngredient) -> int:
        token = (item.raw_token or "").strip()
        if _ADDITIVE_PATTERN.search(token):
            return 0
        if _BULK_PATTERN.match(token):
            return 2
        return 1

    return sorted(unresolved, key=rank)
