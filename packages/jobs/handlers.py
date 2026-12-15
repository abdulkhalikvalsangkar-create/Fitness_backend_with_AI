"""Job handlers.

Everything unbounded runs here rather than inside an HTTP request (arch.md
principle 3): chemical research, deep research, restaurant investigation,
memory summarisation, aggregate rebuilds, embedding backfills and the sweeps.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from packages.domain.enums import JobType
from packages.domain.models import UserContext
from packages.jobs.registry import JobContext, handler
from packages.storage.repositories.cache import CacheRepository
from packages.storage.repositories.health import HealthRepository
from packages.storage.repositories.jobs import JobRepository
from packages.storage.repositories.admin_settings import AdminSettingRepository
from packages.storage.repositories.ratelimit import RateLimitRepository

logger = logging.getLogger(__name__)


@handler(JobType.PRODUCT_SCAN)
def rerun_product_scan(ctx: JobContext) -> dict[str, Any]:
    """Rerun a product scan after all chemical research children finish."""
    from packages.product import ProductAnalyzer
    from packages.storage.blobs import BlobStore

    dependencies = ctx.session.execute(
        text(
            "SELECT child.job_id, child.status, child.error "
            "FROM job_dependency dep "
            "JOIN job child ON child.job_id = dep.child_job_id "
            "WHERE dep.parent_job_id = :parent"
        ),
        {"parent": ctx.job_id},
    ).mappings().all()
    if not dependencies:
        raise ValueError(f"product_scan {ctx.job_id} has no child jobs")

    active = [
        row["job_id"]
        for row in dependencies
        if row["status"] in {"queued", "running"}
    ]
    if active:
        raise ValueError(f"product scan dependencies are not terminal: {active[0]}")

    user_id = str(ctx.payload.get("user_id") or ctx.user_id or "")
    attachment_ids = ctx.payload.get("attachment_ids") or []
    barcode = ctx.payload.get("barcode")
    if not user_id or not (attachment_ids or barcode):
        raise ValueError("product_scan requires user_id and attachment_ids or a barcode")

    store = BlobStore(ctx.session)
    images: list[bytes] = []
    for attachment_id in attachment_ids:
        blob = store.get(str(attachment_id), user_id=user_id)
        if blob is None:
            raise ValueError(f"attachment not found: {attachment_id}")
        images.append(blob.read())

    context_payload = ctx.payload.get("context")
    context = UserContext.model_validate(context_payload) if context_payload else None
    analysis, trace = ProductAnalyzer(
        ctx.session,
        user_id=user_id,
        jurisdiction=str(ctx.payload.get("jurisdiction") or "IN"),
    ).analyze(
        images,
        context=context,
        product_class=ctx.payload.get("product_class"),
        attachment_ids=attachment_ids,
        scan_id=ctx.payload.get("scan_id"),
        enqueue_research=False,
        label_scan=bool(ctx.payload.get("label_scan")),
        hint=ctx.payload.get("hint") if isinstance(ctx.payload.get("hint"), dict) else None,
        barcode=barcode if isinstance(barcode, str) and not images else None,
    )
    from packages.chains.explain import attach_explanation
    from packages.orchestrator.templates import product_blocks
    from packages.product.summary import product_summary

    failed_dependencies = [
        row["job_id"] for row in dependencies if row["status"] == "failed"
    ]

    blocks = product_blocks(analysis)
    # Without this, a scan that needed chemical research (i.e. every scan
    # that reaches this handler at all) finalises through product_blocks()
    # alone and never gets the LLM narration the synchronous path has.
    attach_explanation(blocks, analysis)

    return {
        "status": "completed",
        "scan_type": "product",
        "analysis": analysis.model_dump(mode="json"),
        **product_summary(analysis),
        "blocks": [block.model_dump(mode="json") for block in blocks],
        "failed_dependencies": failed_dependencies,
        "trace": trace.__dict__,
    }


@handler(JobType.CONTEXT_AGGREGATE)
def rebuild_user_aggregates(ctx: JobContext) -> dict[str, Any]:
    """arch.md 6.1: rolling windows are maintained by a job, not per request.

    Writing a section bumps its `version`, which is exactly what busts the
    cache entries that read that section — and nothing else.
    """
    user_id = ctx.payload.get("user_id") or ctx.user_id
    if not user_id:
        raise ValueError("context_aggregate requires user_id")

    repo = HealthRepository(ctx.session, user_id)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    written: list[str] = []

    vitals = repo.build_vitals()
    repo.put_aggregate(
        "vitals",
        vitals.model_dump(mode="json"),
        completeness=1.0 if vitals.latest else 0.0,
        fresh_as_of=now,
    )
    written.append("vitals")

    nutrition = repo.build_nutrition()
    repo.put_aggregate(
        "nutrition",
        nutrition.model_dump(mode="json"),
        completeness=1.0 if nutrition.latest_day else 0.0,
        fresh_as_of=now,
    )
    written.append("nutrition")

    activity = repo.build_activity()
    repo.put_aggregate(
        "activity",
        activity.model_dump(mode="json"),
        completeness=1.0 if activity.recent else 0.0,
        fresh_as_of=now,
    )
    written.append("activity")

    try:
        from packages.biological_age.weekly_inputs import refresh_recent_weeks

        refresh_recent_weeks(ctx.session, user_id)
        written.append("bioage_weekly")
    except Exception:  # never let this sink the other aggregates
        logger.warning("weekly biological-age inputs not refreshed for %s", user_id, exc_info=True)

    medical = repo.latest_medical()
    repo.put_aggregate(
        "medical",
        medical.model_dump(mode="json"),
        completeness=1.0 if medical.report_date else 0.0,
        fresh_as_of=now,
    )
    written.append("medical")

    derived = repo.build_derived()
    repo.put_aggregate("derived", derived.model_dump(mode="json"), completeness=1.0, fresh_as_of=now)
    written.append("derived")

    # The user's cached answers were built on the old aggregates.
    CacheRepository(ctx.session).invalidate_scope(user_id)

    return {"user_id": user_id, "sections": written}


@handler(JobType.MEMORY_SUMMARISE)
def summarise_memory(ctx: JobContext) -> dict[str, Any]:
    """arch.md 12: the rolling summary and structured facts update off the
    critical path, after the turn has already been answered."""
    from packages.chains.memory import FactExtractor, MemorySummariser
    from packages.chains.providers import is_configured
    from packages.storage.repositories.conversation import ConversationRepository

    session_id = ctx.require("session_id")
    user_id = ctx.payload.get("user_id") or ctx.user_id
    if not user_id:
        raise ValueError("memory_summarise requires user_id")

    if not is_configured():
        return {"status": "skipped", "reason": "no model provider configured"}

    repo = ConversationRepository(ctx.session)
    turns = repo.recent_turns(session_id, user_id, limit=20)
    if not turns:
        return {"status": "skipped", "reason": "no turns"}

    previous = repo.get_summary(session_id, user_id)
    summary = MemorySummariser().summarise(
        [{"role": t["role"], "content": t["content"] or ""} for t in turns], previous
    )
    if summary and summary != previous:
        repo.put_summary(session_id, user_id, summary, turn_count=len(turns))

    # Structured facts are queryable and user-deletable; the prose summary is not.
    facts = FactExtractor().extract(
        [{"role": t["role"], "content": t["content"] or ""} for t in turns]
    )
    for fact in facts:
        repo.remember(user_id, fact.kind, fact.value, confidence=fact.confidence)

    return {
        "session_id": session_id,
        "summary_updated": bool(summary and summary != previous),
        "facts_extracted": len(facts),
    }


@handler(JobType.PROFILE_CAPTURE)
def capture_profile(ctx: JobContext) -> dict[str, Any]:
    """Store health, fitness and preference facts the user stated in chat.

    Runs off the critical path: the turn is already answered by the time this
    executes, so the user never waits on bookkeeping. Idempotent per turn.

    Consent is checked per destination, not once at the top — someone may have
    granted PROFILE but not VITALS, and that must mean "remember my allergy,
    do not record my weight" rather than all-or-nothing.
    """
    from packages.chains.capture import HealthCaptureChain, normalise_metric
    from packages.chains.providers import is_configured
    from packages.domain.enums import ConsentScope
    from packages.storage.repositories.conversation import ConversationRepository
    from packages.storage.repositories.health import HealthRepository
    from packages.storage.repositories.users import UserRepository

    user_id = ctx.payload.get("user_id") or ctx.user_id
    if not user_id:
        raise ValueError("profile_capture requires user_id")

    if not is_configured():
        return {"status": "skipped", "reason": "no model provider configured"}

    consent = UserRepository(ctx.session).get_consent(user_id)
    granted = set(consent.granted_scopes)
    may_write_vitals = ConsentScope.VITALS in granted
    may_write_profile = ConsentScope.PROFILE in granted

    if not (may_write_vitals or may_write_profile):
        return {"status": "skipped", "reason": "no consent for vitals or profile"}

    session_id = ctx.payload.get("session_id")
    messages = ctx.payload.get("messages")
    if not messages and session_id:
        turns = ConversationRepository(ctx.session).recent_turns(session_id, user_id, limit=8)
        messages = [{"role": t["role"], "content": t["content"] or ""} for t in turns]
    if not messages:
        return {"status": "skipped", "reason": "no messages"}

    captured = HealthCaptureChain().capture(messages)

    health = HealthRepository(ctx.session, user_id)
    conversation = ConversationRepository(ctx.session)
    written = {"metrics": 0, "preferences": 0, "dropped": 0}
    added_medical: dict[str, list[str]] = {}

    if may_write_vitals:
        for metric in captured.metrics:
            if metric.confidence < 0.6:
                written["dropped"] += 1
                continue
            normalised = normalise_metric(metric.metric, metric.value, metric.unit)
            if normalised is None:
                written["dropped"] += 1
                continue
            value, unit = normalised
            health.record_metric(metric.metric, value, unit, source="chat")
            written["metrics"] += 1

    if may_write_profile:
        medical = captured.medical
        added_medical = health.merge_medical(
            allergies=medical.allergies,
            conditions=medical.conditions,
            medications=medical.medications,
            source="chat",
        )
        if medical.pregnancy_status and medical.pregnancy_status != "none":
            UserRepository(ctx.session).upsert_profile(
                user_id, pregnancy_status=medical.pregnancy_status
            )

        for preference in captured.preferences:
            if preference.confidence < 0.6:
                written["dropped"] += 1
                continue
            conversation.remember(
                user_id,
                preference.kind,
                preference.value,
                confidence=preference.confidence,
                source_turn_id=ctx.payload.get("turn_id"),
            )
            written["preferences"] += 1

    # What the assistant knows about this user changed, so anything it said
    # earlier from the old context may no longer be the right answer.
    if written["metrics"] or written["preferences"] or any(added_medical.values()):
        CacheRepository(ctx.session).invalidate_scope(user_id)

    return {
        "user_id": user_id,
        "metrics": written["metrics"],
        "preferences": written["preferences"],
        "dropped": written["dropped"],
        "medical_added": {k: v for k, v in added_medical.items() if v},
    }


@handler(JobType.CHEMICAL_RESEARCH)
def research_chemical(ctx: JobContext) -> dict[str, Any]:
    """arch.md 8.4: an unknown ingredient enqueues here rather than blocking
    the scan.

    Two stages, both gated by an LLM confirming the token is actually a real
    ingredient/chemical/additive before anything touches PubChem or the
    shared KB:

      1. PubChem via ChemicalEtl (unchanged) — a real dossier when PubChem
         has the compound.
      2. A minimal "identified" record when PubChem has nothing (common for
         bare category/bulk terms like "natural flavouring") — no hazard
         assertions are written, so the rules engine reports UNKNOWN rather
         than a verdict nobody actually assessed.

    Either way the dossier lands as `draft`, then may be explicitly published
    according to the admin review-control setting, same as before.
    """
    from packages.chains.ingredient_verify import IngredientVerifier
    from packages.chains.providers import is_configured
    from packages.etl.chemical import ChemicalEtl
    from packages.product.resolver import extract_identifiers
    from packages.storage.repositories.chemicals import ChemicalRepository

    token = ctx.require("token")
    # A bare "627"/"331(iii)"-style token IS the E-number, by definition an
    # additive — without this, a newly-researched additive is written with
    # no e_number at all and never classified as one (`_is_additive()` in
    # templates.py has nothing to key on), even once correctly identified.
    detected_e_number = extract_identifiers(str(token)).get("e_number")
    review_mode = (
        AdminSettingRepository(ctx.session).get("review_status_control_of_product") or "manual"
    ).strip().lower()

    verdict = IngredientVerifier().verify(str(token)) if is_configured() else None
    if verdict is None:
        # Provider unavailable or the call failed outright — this is not a
        # judgement that the token isn't an ingredient, so the job's own
        # retry/backoff should try again later rather than silently dropping
        # it for good.
        raise RuntimeError(f"ingredient verification unavailable for {token!r}")

    if not verdict.is_ingredient:
        return {
            "token": token,
            "status": "rejected",
            "reason": verdict.reason or "not a recognised ingredient",
        }

    canonical = verdict.canonical_name.strip() or str(token)
    etl = ChemicalEtl(ctx.session)
    outcome = etl.ingest(canonical, with_evidence=True, e_number=detected_e_number)

    if not outcome.ok:
        if not outcome.chemical_id:
            # Not even a usable id could be derived from the name — nothing
            # to write.
            return {"token": token, "status": "not_found", "reason": outcome.error}

        # PubChem has no single-compound match. The LLM already confirmed
        # this names a real ingredient, so it's still worth marking
        # "identified" for next time rather than leaving it unresolved
        # forever — written with no hazard assertions at all, which is what
        # makes the rules engine report hazard_level UNKNOWN instead of
        # inventing a verdict nobody actually assessed.
        chemicals = ChemicalRepository(ctx.session)
        chemicals.upsert_chemical(
            chemical_id=outcome.chemical_id,
            display_name=canonical.title(),
            e_number=detected_e_number,
            review_status="draft",
        )
        chemicals.add_synonym(outcome.chemical_id, canonical, kind="synonym")
        if canonical.lower() != str(token).lower():
            chemicals.add_synonym(outcome.chemical_id, str(token), kind="synonym")

        published_automatically = False
        if review_mode == "automatic":
            published_automatically = etl.review(
                outcome.chemical_id, reviewer="auto", mode="automatic"
            )

        return {
            "token": token,
            "status": "published" if published_automatically else "drafted",
            "chemical_id": outcome.chemical_id,
            "created": True,
            "source": "llm_verified_no_pubchem_match",
            "hazard_level": "unknown",
            "review_required": not published_automatically,
            "review_status_control": review_mode,
            "reviewed_by": "auto" if published_automatically else None,
        }

    # ChemicalEtl.ingest() only ever records the canonical name (e.g.
    # "Citric Acid") as a synonym — never the raw token actually printed on
    # the label ("330"). Without this, a bare INS/E-number that PubChem
    # happily resolves still never matches on a later scan: nothing links
    # "330" itself to the published "citric_acid" dossier, so it stays
    # "unresolved" forever even though the KB has it.
    if canonical.lower() != str(token).lower():
        ChemicalRepository(ctx.session).add_synonym(
            outcome.chemical_id, str(token), kind="synonym"
        )

    published_automatically = False
    if review_mode == "automatic":
        published_automatically = etl.review(
            outcome.chemical_id,
            reviewer="auto",
            mode="automatic",
        )
    elif review_mode != "manual":
        logger.warning(
            "unknown review_status_control_of_product=%r; keeping chemical %s as draft",
            review_mode,
            outcome.chemical_id,
        )

    return {
        "token": token,
        "status": "published" if published_automatically else "drafted",
        "chemical_id": outcome.chemical_id,
        "created": outcome.created,
        "synonyms": outcome.synonyms_added,
        "assertions": outcome.assertions_added,
        "evidence": outcome.evidence_added,
        "external_calls": outcome.external_calls,
        "notes": outcome.notes,
        "review_required": not published_automatically,
        "review_status_control": review_mode,
        "reviewed_by": "auto" if published_automatically else None,
    }


@handler(JobType.ETL_CHEMICAL_KB)
def etl_chemical_kb(ctx: JobContext) -> dict[str, Any]:
    """Bulk ingest. Payload: {"names": [...]}."""
    from packages.etl.chemical import ChemicalEtl

    names = ctx.payload.get("names") or []
    if not isinstance(names, list) or not names:
        raise ValueError("etl_chemical_kb requires a non-empty 'names' list")

    etl = ChemicalEtl(ctx.session)
    ingested, failed, calls = [], [], 0

    # Bounded per job: a 5,000-name list is many jobs, not one that runs for
    # hours and dies holding a lease.
    for name in names[:50]:
        outcome = etl.ingest(str(name), with_evidence=ctx.payload.get("with_evidence", True))
        calls += outcome.external_calls
        (ingested if outcome.ok else failed).append(
            outcome.chemical_id if outcome.ok else {"name": name, "error": outcome.error}
        )

    return {
        "ingested": ingested,
        "failed": failed,
        "external_calls": calls,
        "remaining": max(0, len(names) - 50),
    }


@handler(JobType.DEEP_RESEARCH)
def deep_research(ctx: JobContext) -> dict[str, Any]:
    """arch.md 9.4: broad questions exceeding the source budget become a job.

    Gathers literature, scores independence, stores it, then synthesises — so
    the next person asking the same thing is answered from the store.
    """
    from packages.connectors.literature import EuropePMCConnector
    from packages.domain.enums import SourceTier
    from packages.evidence.independence import score_independence
    from packages.evidence.synthesis import EvidenceSynthesiser
    from packages.storage.repositories.evidence import EvidenceRepository

    question = ctx.require("question")
    repo = EvidenceRepository(ctx.session)

    papers = EuropePMCConnector().search(str(question), limit=12)
    stored = 0
    for paper in papers:
        score = score_independence(paper.grants)
        repo.upsert_document(
            paper.source_id,
            title=paper.title,
            container=paper.container,
            url=paper.url,
            tier=SourceTier.T3_PRIMARY,
            year=paper.year,
            study_design=paper.study_design,
            funder_class=str(score.funder_class.value),
            independence=score.value,
            abstract=paper.abstract,
        )
        if paper.abstract:
            repo.add_chunk(paper.source_id, 0, paper.abstract)
        stored += 1

    synthesis = EvidenceSynthesiser(ctx.session).answer(str(question))

    return {
        "question": question,
        "sources_stored": stored,
        "sources_used": synthesis.sources_used,
        "answer": synthesis.answer,
        "consensus": synthesis.consensus,
        "disagreement": synthesis.disagreement,
        "caveats": synthesis.caveats,
        "citations": [c.model_dump(mode="json") for c in synthesis.citations],
        "error": synthesis.error,
    }


@handler(JobType.RESTAURANT_INVESTIGATION)
def investigate_restaurant(ctx: JobContext) -> dict[str, Any]:
    """arch.md 11.3: async from day one, with progressive results.

    review_status_control_of_restaurant mirrors review_status_control_of_product
    (research_chemical, above) so both scan types are administered the same
    way. It is read and reported here but does not gate anything yet: unlike
    chemicals, restaurant findings are not written to a draft/published KB —
    the regulatory/recalls/news/complaints stages are still stubs with nothing
    to hold back for review.
    """
    from packages.restaurant.analyzer import RestaurantAnalyzer

    query = ctx.payload.get("query") or ctx.payload.get("place_id")
    if not query:
        raise ValueError("restaurant_investigation requires a query or place_id")

    review_mode = (
        AdminSettingRepository(ctx.session).get("review_status_control_of_restaurant")
        or "manual"
    ).strip().lower()

    report = RestaurantAnalyzer().analyze(str(query), place_id=ctx.payload.get("place_id"))

    return {
        "query": query,
        "place_resolved": report.place.resolved,
        "branch_confirmed": report.place.branch_confirmed,
        "place": {
            "place_id": report.place.place_id,
            "name": report.place.name,
            "address": report.place.address,
        },
        "summary": report.summary_line(),
        "findings": report.to_blocks(),
        "no_adverse_findings": report.no_adverse_findings,
        "stages_completed": report.stages_completed,
        "stages_unavailable": report.stages_unavailable,
        "review_status_control": review_mode,
    }


@handler(JobType.OCR)
def run_ocr(ctx: JobContext) -> dict[str, Any]:
    """OCR one stored blob, populating the hash-keyed cache."""
    from packages.product.ocr import OcrService
    from packages.storage.blobs import BlobStore

    blob_id = ctx.require("blob_id")
    blob = BlobStore(ctx.session).get(str(blob_id))
    if blob is None:
        return {"blob_id": blob_id, "status": "not_found"}

    result = OcrService(ctx.session).read(blob.read())
    return {
        "blob_id": blob_id,
        "status": "ok" if result.ok else "failed",
        "cached": result.cached,
        "chars": len(result.text),
        "error": result.error,
    }


@handler(JobType.DATA_EXPORT)
def export_user_data(ctx: JobContext) -> dict[str, Any]:
    """Build the user's data export and hand back a signed, expiring link.

    The owner comes from the job row (`ctx.user_id`), never from the payload:
    `job_enqueue` lets a caller supply an arbitrary payload, and an export of
    someone else's data must not be one `user_id` away.
    """
    from packages.account import export
    from packages.storage.db import session_scope

    user_id = ctx.user_id
    if not user_id:
        raise ValueError("data_export requires a job owner")

    def progress(stage: str, pct: int) -> None:
        # A separate transaction: the handler's own is not committed until the
        # job ends, and the app polls job_status while it runs.
        try:
            with session_scope() as other:
                other.execute(
                    text("UPDATE job SET result = :res WHERE job_id = :jid AND status = 'running'"),
                    {"jid": ctx.job_id, "res": json.dumps({"stage": stage, "progress": pct})},
                )
        except Exception:
            logger.exception("could not record export progress")

    from packages.account import formats

    # Validated again here: the payload is caller-supplied through job_enqueue.
    fmt = formats.get_format(ctx.payload.get("format")).name

    data = export.collect(ctx.session, user_id, progress)
    progress("building PDF" if fmt == "pdf" else "writing file", 98)
    path = export.write_export(user_id, ctx.job_id, data, fmt)

    expires_at = export.link_expiry()
    url = export.download_url(export.sign_link(user_id, ctx.job_id, expires_at, fmt))

    email_row = ctx.session.execute(
        text("SELECT email FROM app_user WHERE user_id = :uid"), {"uid": user_id}
    ).first()
    emailed = export.send_link_email((email_row[0] if email_row else None) or "", url, expires_at)

    return {
        "stage": "done",
        "progress": 100,
        "format": fmt,
        "filename": formats.download_filename(formats.FORMATS[fmt]),
        "download_url": url,
        "expires_at": expires_at.isoformat(),
        "size_bytes": path.stat().st_size,
        "emailed": emailed,
    }


@handler(JobType.EMBEDDING_BACKFILL)
def backfill_embeddings(ctx: JobContext) -> dict[str, Any]:
    """Embed whatever still lacks a vector.

    Re-queues itself while work remains, so one cron tick eventually embeds a
    whole corpus without any single job holding a lease for hours.
    """
    from packages.chains.embeddings import (
        backfill_chemical_synonyms,
        backfill_evidence_chunks,
        backfill_faq_surfaces,
    )
    from packages.chains.providers import is_configured

    if not is_configured():
        return {"status": "skipped", "reason": "no model provider configured"}

    results = {
        "faq": backfill_faq_surfaces(ctx.session),
        "chemicals": backfill_chemical_synonyms(ctx.session),
        "evidence": backfill_evidence_chunks(ctx.session),
    }

    remaining = sum(r["pending"] for r in results.values())
    if remaining:
        JobRepository(ctx.session).enqueue(
            job_type=JobType.EMBEDDING_BACKFILL,
            payload={},
            priority=300,
            delay_seconds=30,
        )

    return {**results, "remaining": remaining}


def _auto_publish_drafts(session) -> int:
    """Catch up anything still `draft` when the admin has review set to
    automatic.

    `research_chemical` only auto-publishes the chemical it just researched
    — a chemical that was draft before automatic review was ever turned on
    (seed data, an older manual-review run, an ETL path that never called
    `review()`) stays draft forever otherwise, which is exactly why a
    long-resolved, ordinary ingredient like "Sugar" can still show
    "unverified / pending review" in the app with the setting on automatic.
    """
    from packages.etl.chemical import ChemicalEtl

    mode = (
        AdminSettingRepository(session).get("review_status_control_of_product") or "manual"
    ).strip().lower()
    if mode != "automatic":
        return 0

    etl = ChemicalEtl(session)
    published = 0
    for row in etl.pending_review(limit=200):
        if etl.review(row["chemical_id"], reviewer="auto", mode="automatic"):
            published += 1
    return published


def run_maintenance(session) -> dict[str, int]:
    """Housekeeping the worker runs on a slow tick.

    With no Redis there is nothing that expires on its own, so expiry has to be
    swept: cache TTLs, rate-limit windows, finished jobs, orphaned blobs, and
    leases left behind by a killed process.
    """
    from packages.storage.blobs import BlobStore

    cache_repo = CacheRepository(session)
    job_repo = JobRepository(session)
    rate_repo = RateLimitRepository(session)

    stats = {
        "cache_expired": cache_repo.purge_expired(),
        "cache_pruned": cache_repo.prune_cold(),
        "rate_limits_purged": rate_repo.purge_expired(),
        "leases_reaped": job_repo.reap_expired_leases(),
        "chemicals_auto_published": _auto_publish_drafts(session),
    }

    try:
        stats["blobs_purged"] = BlobStore(session).purge_expired()
    except Exception:
        logger.exception("blob purge failed; continuing")
        stats["blobs_purged"] = 0

    try:
        from packages.account.export import purge_expired_files

        stats["export_files_purged"] = purge_expired_files()
    except Exception:
        logger.exception("export purge failed; continuing")
        stats["export_files_purged"] = 0

    return stats
