"""Graph nodes (arch.md 4.3).

Each function takes and returns `ConversationState` and writes only the fields
it owns. They are plain functions so the sequencer in `pipeline.py` can be
replaced by a LangGraph `StateGraph` in phase 2 without touching this file.
"""

from __future__ import annotations

import logging
import re
from typing import Optional

from sqlalchemy.orm import Session

from packages.cache import CacheService, build_cache_key, context_fingerprint
from packages.common.text import normalise_question, sha256_hex
from packages.config import get_settings
from packages.domain.enums import (
    BlockType,
    CacheTier,
    ConsentScope,
    FaqCategory,
    JobType,
    ProductUnidentifiedReason,
    RouteLabel,
    SafetyClass,
)
from packages.domain.enums import SafetyFlagKind, Severity
from packages.domain.models import (
    AnswerBlock,
    AnswerPayload,
    ConversationState,
    DataGap,
    SafetyFlag,
    SectionMeta,
    UserContext,
)
from packages.orchestrator import templates
from packages.orchestrator.router import Router
from packages.storage.repositories.conversation import ConversationRepository
from packages.storage.repositories.faq import FaqRepository
from packages.storage.repositories.health import HealthRepository
from packages.storage.repositories.jobs import JobRepository
from packages.storage.repositories.users import UserRepository

logger = logging.getLogger(__name__)

# Which consent scope gates which context section.
SECTION_SCOPES = {
    "profile": ConsentScope.PROFILE,
    "vitals": ConsentScope.VITALS,
    "nutrition": ConsentScope.NUTRITION,
    "activity": ConsentScope.ACTIVITY,
    "medical": ConsentScope.LABS,
}


def ingest(state: ConversationState, session: Session) -> ConversationState:
    """Normalise input and make sure the user row exists."""
    users = UserRepository(session)
    if not users.exists(state.request.user_id):
        users.upsert(
            state.request.user_id,
            locale=state.request.locale,
            jurisdiction=state.request.jurisdiction,
        )
    state.input.text = (state.input.text or "").strip()
    return state


def guard_in(state: ConversationState, session: Session) -> ConversationState:
    """Safety triage runs here; the router reuses the same detectors so a
    blocking flag short-circuits before any spend."""
    return state


def load_history(state: ConversationState, session: Session) -> ConversationState:
    """Fetch this session's recent turns once, early, so every later node
    that wants conversational continuity reads the same data instead of
    each querying separately: language detection's short-message handling,
    the router's S4 classifier (a context-free follow-up like "tell me in
    Hindi" needs to see the question it refers to), and casual/small-talk
    replies, which previously carried no memory of the conversation at all.
    """
    state.history = ConversationRepository(session).recent_turns(
        state.request.session_id, state.request.user_id, limit=6
    )
    return state


def _format_recent_context(history: Optional[list[dict]], limit: int = 4) -> Optional[str]:
    """Render the tail of state.history as plain "role: content" lines, for
    anything that wants conversational context in a prompt. None when there
    is nothing to show, so callers can skip an empty context block entirely
    rather than printing a blank header."""
    if not history:
        return None
    lines = [f"{t.get('role', '?')}: {t['content']}" for t in history[-limit:] if t.get("content")]
    return "\n".join(lines) if lines else None


def detect_language(state: ConversationState, session: Session) -> ConversationState:
    """First layer (runs before routing): decide which language the reply
    should be in.

    The model names a language; that name is never trusted directly — it is
    checked against packages.chains.language.SUPPORTED_LANGUAGES right here,
    the one deterministic gate, before state.flags.reply_language is set to
    it. An unsupported language leaves reply_language at the safe default
    and flags language_supported=False, which the pipeline uses to
    short-circuit to a fixed decline before context_build/route ever run.
    """
    from packages.chains.language import DEFAULT_LANGUAGE, LanguageDetector
    from packages.chains.providers import is_configured

    text = state.input.text or ""
    if not is_configured():
        logger.info(
            "turn %s language detection: skipped (no model configured); reply_language=%s",
            state.request.turn_id,
            DEFAULT_LANGUAGE,
        )
        state.flags.reply_language = DEFAULT_LANGUAGE
        state.flags.language_supported = True
        return state

    if not text.strip():
        logger.info(
            "turn %s language detection: skipped (empty message); reply_language=%s",
            state.request.turn_id,
            DEFAULT_LANGUAGE,
        )
        state.flags.reply_language = DEFAULT_LANGUAGE
        state.flags.language_supported = True
        return state

    recent_context = None
    if len(text.strip()) <= 12:
        # A bare "yes"/"ok"/"ha" carries no language signal of its own;
        # let the detector see what language the conversation has been in
        # rather than guessing blind. state.history was already fetched by
        # load_history() -- no separate query here.
        recent_context = _format_recent_context(state.history, limit=4)
        logger.info(
            "turn %s language detection: short message (%d chars), recent context %s",
            state.request.turn_id,
            len(text.strip()),
            "attached" if recent_context else "unavailable",
        )

    detector = LanguageDetector()
    language, is_supported, rationale = detector.detect(text, recent_context=recent_context)
    for completion in detector.costs:
        state.telemetry.token_costs.append(completion.to_cost("language_detect"))

    # Step 1 (model output) and step 2 (the deterministic allowlist check
    # against SUPPORTED_LANGUAGES) are both visible here, on one line per
    # turn — same spirit as route()'s own logging below.
    logger.info(
        "turn %s language detection: model said %r (supported=%s) -- %s; input=%r",
        state.request.turn_id,
        language,
        is_supported,
        rationale[:160] if rationale else "",
        text[:120],
    )

    state.flags.language_supported = is_supported
    state.flags.reply_language = language if is_supported else DEFAULT_LANGUAGE

    if not is_supported:
        logger.info(
            "turn %s language detection: %r unsupported, declining with supported-languages list",
            state.request.turn_id,
            language,
        )

    return state


def unsupported_language_response(state: ConversationState, session: Session) -> ConversationState:
    """Deterministic decline for a detected language outside the supported
    set — never a model call, same reasoning as off_topic_response."""
    from packages.chains.language import SUPPORTED_LANGUAGES

    state.draft.answer_blocks = [templates.unsupported_language_block(SUPPORTED_LANGUAGES)]
    return state


def context_build(state: ConversationState, session: Session) -> ConversationState:
    """Assemble `UserContext` from consent-filtered, precomputed aggregates.

    arch.md 6.1: bounded indexed reads only. When an aggregate is missing, the
    section is built live once and a rebuild job is queued, so the slow path
    happens at most once per user rather than once per request.
    """
    user_id = state.request.user_id
    users = UserRepository(session)
    health = HealthRepository(session, user_id)

    state.consent = users.get_consent(user_id)
    context = UserContext(user_id=user_id)
    needs_rebuild = False

    profile, profile_version = users.get_profile(user_id)
    if state.consent.allows(ConsentScope.PROFILE):
        context.profile = profile
        context.meta["profile"] = SectionMeta(
            completeness=1.0 if profile.display_name or profile.weight_kg else 0.0,
            version=str(profile_version or 0),
        )
    else:
        context.meta["profile"] = SectionMeta(
            withheld=True, withheld_reason="consent scope 'profile' not granted"
        )
        state.flags.data_gaps.append(
            DataGap(
                field="profile",
                why_it_matters="answers cannot be personalised without it",
                how_to_supply="grant the profile permission in settings",
            )
        )

    for section in ("vitals", "nutrition", "activity", "medical"):
        scope = SECTION_SCOPES[section]
        if not state.consent.allows(scope):
            context.meta[section] = SectionMeta(
                withheld=True, withheld_reason=f"consent scope '{scope.value}' not granted"
            )
            continue

        aggregate = health.get_aggregate(section)
        if aggregate is not None:
            payload, meta = aggregate
            _apply_section(context, section, payload)
            context.meta[section] = meta
            continue

        needs_rebuild = True
        _apply_section(context, section, _build_live(health, section))
        context.meta[section] = SectionMeta(completeness=0.5, version="0")

    _ensure_safety_facts(context, health, state)

    derived = health.get_aggregate("derived")
    if derived is not None:
        payload, meta = derived
        _apply_section(context, "derived", payload)
        context.meta["derived"] = meta

    if needs_rebuild:
        JobRepository(session).enqueue(
            job_type=JobType.CONTEXT_AGGREGATE,
            payload={"user_id": user_id},
            user_id=user_id,
            priority=50,
            idempotency_key=f"agg:{user_id}",
        )

    state.context = context
    return state


def _ensure_safety_facts(
    context: UserContext, health: HealthRepository, state: ConversationState
) -> None:
    """Guarantee allergies, conditions and medications are present and current.

    Two ways they were being lost, both of which end with a product scan
    failing to warn someone about an ingredient they react to:

    1. CONSENT. The whole `medical` section is gated on ConsentScope.LABS,
       because it also carries lab values. But an allergy is not a lab result —
       it is a safety fact, and gating it behind lab-sharing meant a user who
       granted PROFILE but declined LABS had their declared peanut allergy
       withheld from the scanner that exists to protect them. Lab VALUES stay
       behind LABS; the safety fields are available under PROFILE.

    2. STALENESS. Sections are served from precomputed aggregates. An allergy
       captured from conversation two minutes ago is not in yesterday's
       aggregate, so the scan ran against an allergy list that did not include
       it. Safety fields are therefore read live — one indexed row — rather
       than waiting for the aggregate job.

    Union, never replace: whatever the aggregate already had is kept.
    """
    if not state.consent.allows(ConsentScope.PROFILE):
        return

    try:
        live = health.latest_medical()
    except Exception:
        logger.exception("could not read live medical facts for %s", state.request.user_id)
        return

    for field_name in ("allergies", "conditions", "medications"):
        existing = list(getattr(context.medical, field_name, None) or [])
        seen = {v.strip().lower() for v in existing}
        for value in getattr(live, field_name, None) or []:
            if value and value.strip().lower() not in seen:
                existing.append(value)
                seen.add(value.strip().lower())
        setattr(context.medical, field_name, existing)

    # The section may have been marked withheld for lack of LABS consent; it is
    # no longer empty, and the caller's completeness reporting should say so.
    meta = context.meta.get("medical")
    if meta is not None and meta.withheld and any(
        getattr(context.medical, f, None) for f in ("allergies", "conditions", "medications")
    ):
        meta.withheld_reason = (
            "lab values withheld (consent scope 'labs' not granted); "
            "safety facts included"
        )


def _apply_section(context: UserContext, section: str, payload: dict) -> None:
    """Validate an aggregate blob into its typed section, tolerating drift."""
    if not payload:
        return
    from packages.domain.models import Activity, Derived, MedicalSnapshot, Nutrition, Vitals

    model = {
        "vitals": Vitals,
        "nutrition": Nutrition,
        "activity": Activity,
        "medical": MedicalSnapshot,
        "derived": Derived,
    }.get(section)
    if model is None:
        return
    try:
        setattr(context, section, model.model_validate(payload))
    except Exception as exc:
        # A stale aggregate written by older code should degrade the answer,
        # not fail the turn.
        logger.warning("aggregate for section %s failed validation: %s", section, exc)


def _build_live(health: HealthRepository, section: str) -> dict:
    builder = {
        "vitals": health.build_vitals,
        "nutrition": health.build_nutrition,
        "activity": health.build_activity,
        "medical": health.latest_medical,
    }.get(section)
    if builder is None:
        return {}
    try:
        return builder().model_dump(mode="json")
    except Exception:
        logger.exception("live build failed for section %s", section)
        return {}


# Best-effort match for the model's own continuation offer (the exact
# wording in personal.py's _LONG_LIST_INSTRUCTION is only a suggestion, e.g.
# "Want the next 10?" or "I'll keep going if you want the rest" -- both seen
# live). Used only to decide whether an ambiguous "ok"/"cool"/"great" should
# skip the router's free greeting shortcut; a missed match just falls back
# to today's existing behaviour, never worse.
_LIST_CONTINUATION_OFFER_RE = re.compile(
    r"want\s+(the\s+)?next|want\s+more|"
    r"(like\s+(me\s+)?to\s+)?continue|keep\s+going|"
    r"if\s+you\s+want\s+(the\s+)?(rest|more)|"
    r"ask\s+for\s+(the\s+)?(rest|more)|"
    r"let\s+me\s+know\s+if\s+you.{0,20}(more|continue|rest)",
    re.IGNORECASE,
)


def _last_reply_offered_more(history: Optional[list[dict]]) -> bool:
    if not history:
        return False
    for turn in reversed(history):
        if turn.get("role") == "assistant":
            return bool(_LIST_CONTINUATION_OFFER_RE.search(str(turn.get("content") or "")))
        if turn.get("role") == "user":
            # No assistant turn since the user's own last message: nothing
            # to check against.
            return False
    return False


def route(state: ConversationState, session: Session) -> ConversationState:
    from packages.storage.repositories.pending_write import PendingWriteRepository

    pending = False
    try:
        pending = PendingWriteRepository(session, state.request.user_id).has_pending(
            state.request.session_id
        )
    except Exception:
        logger.warning("could not check pending-write state; routing as usual", exc_info=True)

    # A short, context-free follow-up ("ok then tell me in hindi") carries no
    # topic words of its own; without the question it answers, the S4
    # classifier has nothing to tie it to and drops it to OFF_TOPIC. Giving
    # it the last couple of exchanges lets it recognise the follow-up for
    # what it is.
    recent_context = _format_recent_context(state.history, limit=4)

    outcome = Router(session).route(
        state.input.text,
        locale=state.request.locale,
        has_attachments=bool(state.input.attachments),
        scan_type=state.input.scan_type,
        has_pending_confirmation=pending,
        recent_context=recent_context,
        has_pending_list_offer=_last_reply_offered_more(state.history),
    )
    state.route = outcome.decision
    state.candidates.faq_hits = outcome.faq_hits
    state.flags.safety_flags.extend(outcome.safety_flags)
    state.flags.has_pending_confirmation = pending
    logger.info(
        "turn %s routed to %s (stage=%s, confidence=%.2f): %r -- %s",
        state.request.turn_id,
        outcome.decision.label.value,
        outcome.decision.stage.value,
        outcome.decision.confidence,
        state.input.text[:120],
        outcome.decision.rationale[:160],
    )
    return state


def cache_probe(state: ConversationState, session: Session) -> tuple[ConversationState, Optional[AnswerPayload]]:
    """arch.md 4.2: runs right after the router for every branch except
    PRODUCT/RESTAURANT with new attachments. A hit short-circuits to compose."""
    if state.route is None:
        return state, None
    if _is_scan_turn(state):
        return state, None
    if state.route.label in (RouteLabel.UNSAFE, RouteLabel.OFF_TOPIC):
        return state, None
    if state.flags.has_pending_confirmation:
        # A cached answer to a generic "yes save it" cannot be correct here:
        # what it needs to do (confirm THIS specific staged token) is
        # different every time, even when the message text is identical to
        # an earlier turn's. Must always reach the real agent.
        return state, None

    key = _cache_key_for(state)
    state.telemetry.cache_key = key.digest

    # L3 needs a query vector. Embedding is skipped for SMALLTALK — those hit
    # L1/L2 on the exact key anyway, and paying for an embedding to
    # semantically match "hi" against "hello" is pure waste.
    embedding = None
    if state.route.label is not RouteLabel.SMALLTALK:
        from packages.chains.embeddings import embed_query

        embedding = embed_query(state.input.text)

    lookup = CacheService(session).probe(
        key,
        embedding=embedding,
        route_label=str(state.route.label.value),
        locale=_cache_locale_for(state),
        safety_class=_safety_class_for(state),
    )
    state.telemetry.cache_status = lookup.tier
    if lookup.hit and lookup.payload is not None:
        return state, lookup.payload
    return state, None


def _is_scan_turn(state: ConversationState) -> bool:
    """A product/restaurant scan: its answer depends on the photo, barcode or
    place — not on the (usually empty) message text the cache is keyed on.

    Caching one would serve the previous scan's result to the next scan by the
    same user, and a barcode-only lookup has no attachment to exempt it.
    """
    if state.route is None or state.route.label not in (RouteLabel.PRODUCT, RouteLabel.RESTAURANT):
        return False
    return bool(state.input.attachments or state.input.scan_type)


def _cache_locale_for(state: ConversationState) -> str:
    """Request locale plus the detected reply language, so a cached answer in
    one reply language is never served — by exact key or L3 semantic match —
    for a request answered in a different one. The embedding model may place
    a French and an English phrasing of the same question close together,
    which would otherwise let a Japanese-reply answer surface for a request
    that must come back in French."""
    return f"{state.request.locale}:{state.flags.reply_language}"


# A message this short or shorter is treated as potentially context-
# dependent for caching purposes — "yes", "more", "continue", "next 10
# please" all fit under it, while a genuine self-contained question like
# "what are the 5 pillars of good health" (38 chars) does not. Picked
# generously above the longest realistic continuation/confirmation phrase,
# in English or translated, rather than tuned to a specific example.
_SHORT_MESSAGE_HISTORY_THRESHOLD = 24


def _history_fingerprint(state: ConversationState, limit: int = 6) -> str:
    """A short hash of the recent turns actually fed into the model for this
    route, so a cached answer is never reused across two different points
    in a conversation that happen to share the same bare text.

    Only called for RouteLabel.PERSONAL, and only for a short message (see
    _SHORT_MESSAGE_HISTORY_THRESHOLD) — PersonalAgent.run() is the only path
    that threads state.history into the prompt at all, but a long,
    self-contained question means the same thing regardless of what came
    before it, so it stays cacheable and reusable across unrelated chatter
    in between, exactly as before this existed. Only a short reply is
    actually ambiguous enough to need this.

    Real bug this closes, seen live: a 25-item list capped at 10 per reply;
    the user said "yes" to get items 11-20, then said "yes" again to get
    21-30 — and was served the cached 11-20 reply right back. Both "yes"
    messages were otherwise identical cache keys (same text, route, scope,
    context fingerprint, locale); only the conversation history leading up
    to each "yes" actually differed, and the key never looked at it.
    """
    if not state.history:
        return "nohistory"
    tail = state.history[-limit:]
    basis = "|".join(
        f"{t.get('role', '?')}:{str(t.get('content') or '')[:300]}" for t in tail
    )
    return sha256_hex(basis)[:16]


def _cache_key_for(state: ConversationState):
    settings = get_settings()
    label = str(state.route.label.value) if state.route else "UNKNOWN"

    # arch.md 7.2: personalised answers are scoped to the user, so they can
    # never be served to anyone else. Only impersonal routes share globally.
    # SMALLTALK is included here because its reply already carries the
    # user's own first name — without per-user scoping, the first "hi" to
    # populate a given cache key would have its name served back to every
    # other user who later sends the same greeting text.
    personal = state.route is not None and state.route.label in (
        RouteLabel.PERSONAL,
        RouteLabel.PRODUCT,
        RouteLabel.RESTAURANT,
        RouteLabel.SMALLTALK,
    )
    faq_personalised = bool(
        state.candidates.faq_hits
        and state.candidates.faq_hits[0].item
        and state.candidates.faq_hits[0].item.required_slots
    )
    scope = state.request.user_id if (personal or faq_personalised) else "global"

    sections_used = state.context.sections_read() if state.context else []
    fingerprint = context_fingerprint(state.context, sections_used)
    is_short_message = len((state.input.text or "").strip()) <= _SHORT_MESSAGE_HISTORY_THRESHOLD
    if state.route is not None and state.route.label is RouteLabel.PERSONAL and is_short_message:
        fingerprint = f"{fingerprint}:{_history_fingerprint(state)}"

    return build_cache_key(
        state.input.text,
        label,
        scope=scope,
        fingerprint=fingerprint,
        locale=_cache_locale_for(state),
        prompt_version=settings.prompt_version,
        model_id=settings.models.large_model,
        kb_version=settings.kb_version,
    )


def _safety_class_for(state: ConversationState) -> SafetyClass:
    hit = state.candidates.faq_hits[0] if state.candidates.faq_hits else None
    if hit and hit.item:
        return hit.item.safety_class
    if state.route and state.route.category is FaqCategory.MEDICAL:
        return SafetyClass.MEDICAL_SENSITIVE
    return SafetyClass.INFORMATIONAL


# -- branch nodes: produce structured blocks, never user-facing prose -------


def safety_response(state: ConversationState, session: Session) -> ConversationState:
    blocking = next((f for f in state.flags.safety_flags if f.blocking), None)
    if blocking is None:
        return state
    state.draft.answer_blocks = [templates.safety_block(blocking.kind)]
    return state


def off_topic_response(state: ConversationState, session: Session) -> ConversationState:
    """Deterministic decline for out-of-scope requests (arch.md 5.3 OFF_TOPIC).

    Never a model call, same reasoning as safety_response: a declined request
    should not be re-answerable by whatever the main model would have said.
    """
    state.draft.answer_blocks = [templates.off_topic_block()]
    return state


def template_reply(state: ConversationState, session: Session) -> ConversationState:
    """Pure small talk (arch.md 5.3 SMALLTALK). A short, varied, model-written
    reply when a model is configured — falling back to the old fixed line
    only if it isn't, or the call fails, so this path never breaks and never
    goes silent."""
    from packages.chains.personal import casual_reply
    from packages.chains.providers import is_configured

    name = state.context.profile.display_name if state.context else None
    first_name = name.split()[0] if name else None

    if is_configured():
        result = casual_reply(first_name, state.input.text, reply_language=state.flags.reply_language)
        for completion in result.completions:
            state.telemetry.token_costs.append(completion.to_cost("casual_reply"))
        if result.ok:
            state.draft.answer_blocks = [templates.text_block("smalltalk_1", result.text)]
            return state
        state.flags.degraded_sources.append("model_provider")

    greeting = f"Hi {first_name}" if first_name else "Hi"
    state.draft.answer_blocks = [
        templates.text_block(
            "smalltalk_1",
            f"{greeting} — ask me about your training, nutrition, health data, "
            f"or scan a product label and I'll break down the ingredients.",
        )
    ]
    return state


def faq_answer(state: ConversationState, session: Session) -> ConversationState:
    """arch.md 5.3 fallback rule: FAQ is provisional. If required slots cannot
    be filled, fall through rather than emit a half-personalised template."""
    hit = state.candidates.faq_hits[0] if state.candidates.faq_hits else None
    if hit is None or hit.item is None:
        return personal_agent(state, session)

    item = hit.item
    gaps = templates.missing_slots(item, state.context)
    if gaps and not item.variants.without_data:
        logger.info("faq %s missing slots %s; falling through to personal", item.id, gaps)
        if state.route:
            state.route.rationale += f" | fell through: unfilled slots {gaps}"
        return personal_agent(state, session)

    text, data_gaps = templates.render_faq(item, state.context)
    state.draft.answer_blocks = [templates.faq_block("faq_1", text, item.id, item.version)]
    state.flags.data_gaps.extend(data_gaps)
    state.draft.disclaimers = templates.disclaimers_for(
        item.safety_class, has_data_gaps=bool(data_gaps)
    )
    return state


def personal_agent(state: ConversationState, session: Session) -> ConversationState:
    """The tool-using agent branch (arch.md 6.2).

    The model gets a context *summary* and reaches for detail through
    user-scoped tools. Every tool is bound to this caller's `user_id`, so it
    cannot address another user's rows whatever the model asks for.
    """
    from packages.chains.personal import DOCUMENT_PREFIX, PersonalAgent, answer_about_document
    from packages.chains.providers import is_configured
    from packages.tools.health_tools import HealthToolset

    about_document = state.input.text.startswith(DOCUMENT_PREFIX)
    # The unmatched-question list is an FAQ authoring backlog. A user's report
    # must not be copied into it.
    if not about_document:
        FaqRepository(session).record_unmatched(
            state.input.text,
            state.request.locale,
            route_label=str(state.route.label.value) if state.route else None,
        )

    context = state.context
    blocks: list[AnswerBlock] = []

    if about_document and is_configured():
        # A document question itself needs no tool (everything to answer it
        # is already in the message), but "save this to my record" does — so
        # the same user-scoped toolset is offered, bounded to a single tool
        # round, not the full agent loop. See answer_about_document's own
        # docstring for why it isn't the full loop by default.
        toolset = HealthToolset(session, state.request.user_id, state.request.session_id)
        result = answer_about_document(
            state.input.text, context, toolset=toolset, reply_language=state.flags.reply_language
        )
        for completion in result.completions:
            state.telemetry.token_costs.append(completion.to_cost("document_answer"))
        if result.ok:
            blocks.append(templates.text_block("document_1", result.text))
            if result.tools_used:
                # A write actually happened: guard_out now has a claim to
                # check the prose against, same as the full personal-agent
                # path already does.
                state.candidates.cache_hits.append(
                    {"kind": "tool_evidence", "evidence": result.evidence_strings()}
                )
                logger.info("document answer used tools: %s", ", ".join(result.tools_used))
        else:
            state.flags.degraded_sources.append("model_provider")
            blocks.append(
                templates.text_block(
                    "document_error_1",
                    "I read your document but couldn't reach the reasoning service just now. "
                    "Try again in a moment.",
                )
            )
        state.draft.answer_blocks = blocks
        return state

    # The metric card is rendered from structured data regardless of whether
    # the model answers — the client can display it natively, and it survives a
    # provider outage.
    if context is not None and context.vitals.latest:
        blocks.append(
            AnswerBlock(
                block_id="metrics_1",
                type=BlockType.METRIC_CARD,
                text=None,
                data={
                    "metrics": [
                        {
                            "metric": m.metric,
                            "value": m.value,
                            "unit": m.unit,
                            "measured_on": str(m.measured_on) if m.measured_on else None,
                        }
                        for m in context.vitals.latest
                    ],
                    "trends": context.derived.trends,
                },
            )
        )

    if not is_configured():
        blocks.append(
            templates.text_block(
                "personal_unavailable_1",
                "I can see your data, but no language model is configured on this "
                "deployment, so I can't talk you through it yet.",
            )
        )
        state.draft.answer_blocks = blocks
        return state

    conversation = ConversationRepository(session)
    # state.history was already fetched by load_history() near the start of
    # the turn -- reused here rather than querying the same rows again.
    history = state.history
    memory_summary = conversation.get_summary(state.request.session_id, state.request.user_id)

    toolset = HealthToolset(session, state.request.user_id, state.request.session_id)
    result = PersonalAgent(toolset).run(
        state.input.text,
        context=context,
        history=[{"role": t["role"], "content": t["content"] or ""} for t in history],
        memory_summary=memory_summary,
        reply_language=state.flags.reply_language,
        has_pending_confirmation=state.flags.has_pending_confirmation,
    )

    for completion in result.completions:
        state.telemetry.token_costs.append(completion.to_cost("personal_agent"))

    if not result.ok:
        state.flags.degraded_sources.append("model_provider")
        blocks.append(
            templates.text_block(
                "personal_error_1",
                "I couldn't reach the reasoning service just now. Your data is above — "
                "try again in a moment.",
            )
        )
        state.draft.answer_blocks = blocks
        return state

    blocks.append(templates.text_block("personal_1", result.text))
    state.draft.answer_blocks = blocks

    # Tool outputs are the evidence guard_out verifies the prose against.
    state.candidates.cache_hits.append(
        {"kind": "tool_evidence", "evidence": result.evidence_strings()}
    )

    if result.tools_used:
        logger.info("personal agent used tools: %s", ", ".join(result.tools_used))

    # arch.md 12: the rolling summary updates off the critical path.
    JobRepository(session).enqueue(
        job_type=JobType.MEMORY_SUMMARISE,
        payload={"session_id": state.request.session_id, "user_id": state.request.user_id},
        user_id=state.request.user_id,
        priority=250,
        delay_seconds=5,
        idempotency_key=f"mem:{state.request.session_id}:{len(history)}",
    )
    return state


def evidence_pipeline(state: ConversationState, session: Session) -> ConversationState:
    """Answer from the stored evidence corpus when it covers the question;
    otherwise enqueue a deep-research job rather than fan out mid-turn
    (arch.md 9.4)."""
    from packages.chains.providers import is_configured
    from packages.evidence.synthesis import EvidenceSynthesiser
    from packages.storage.repositories.evidence import EvidenceRepository

    question = state.input.text
    have_evidence = bool(EvidenceRepository(session).search(question, limit=3))

    if have_evidence and is_configured():
        synthesiser = EvidenceSynthesiser(session)
        result = synthesiser.answer(question)
        for completion in synthesiser.costs:
            state.telemetry.token_costs.append(completion.to_cost("evidence_synthesise"))

        if result.ok:
            blocks = [templates.text_block("research_1", result.answer)]

            if result.disagreement:
                blocks.append(
                    AnswerBlock(
                        block_id="disagreement_1",
                        type=BlockType.TEXT,
                        text=f"Where the evidence disagrees: {result.disagreement}",
                        data={"consensus": result.consensus},
                    )
                )

            blocks.append(
                AnswerBlock(
                    block_id="evidence_1",
                    type=BlockType.EVIDENCE_LIST,
                    text=None,
                    data={
                        "consensus": result.consensus,
                        "sources": [
                            {
                                "id": c.citation_id,
                                "title": c.title,
                                "url": c.url,
                                "tier": str(c.tier.value),
                            }
                            for c in result.citations
                        ],
                    },
                )
            )

            state.draft.answer_blocks = blocks
            state.draft.citations = result.citations
            state.draft.disclaimers = templates.disclaimers_for(SafetyClass.GUIDANCE)

            for caveat in result.caveats:
                state.flags.data_gaps.append(
                    DataGap(field="evidence", why_it_matters=caveat)
                )
            return state

    # Not covered by the corpus: gather it in the background and say so.
    job_id = JobRepository(session).enqueue(
        job_type=JobType.DEEP_RESEARCH,
        payload={"question": question, "locale": state.request.locale},
        user_id=state.request.user_id,
        priority=120,
        idempotency_key=f"research:{normalise_question(question)[:150]}",
    )
    state.draft.answer_blocks = [
        templates.job_pending_block("research_1", [job_id], "that research question")
    ]
    return state


def product_analyzer(state: ConversationState, session: Session) -> ConversationState:
    """Run the scan pipeline and emit structured blocks.

    Everything here is deterministic. The LLM explanation layer (arch.md 8.6)
    attaches later and may only narrate these findings — it cannot add an
    ingredient, and `guard_out` re-checks that it did not.
    """
    from packages.product import ProductAnalyzer
    from packages.storage.blobs import BlobStore

    images = _load_attachment_bytes(state, session)
    hints = state.input.client_hints or {}
    lookup_barcode = hints.get("barcode_lookup") if isinstance(hints.get("barcode_lookup"), str) else None
    if not images and not lookup_barcode:
        state.draft.answer_blocks = [
            templates.product_unidentified_block(ProductUnidentifiedReason.UNREADABLE)
        ]
        state.draft.disclaimers = templates.disclaimers_for(
            SafetyClass.INFORMATIONAL, is_product=True
        )
        return state

    analyzer = ProductAnalyzer(
        session,
        user_id=state.request.user_id,
        jurisdiction=state.request.jurisdiction,
    )
    analysis, trace = analyzer.analyze(
        images,
        context=state.context,
        attachment_ids=[a.attachment_id for a in state.input.attachments],
        scan_id=state.request.turn_id,
        label_scan=bool(hints.get("label_scan")),
        hint=hints.get("hint") if isinstance(hints.get("hint"), dict) else None,
        barcode=None if images else lookup_barcode,
    )
    state.candidates.analyzer_result = analysis

    logger.info(
        "scan: %d ingredient(s), %d resolved, %d external call(s), %.0fms",
        len(analysis.ingredients),
        len(analysis.ingredients) - analysis.unresolved_count,
        trace.external_calls,
        trace.total_ms,
    )

    if analysis.unidentified_reason is not None:
        state.draft.answer_blocks = [
            templates.product_unidentified_block(analysis.unidentified_reason)
        ]
        state.draft.disclaimers = templates.disclaimers_for(
            SafetyClass.INFORMATIONAL, is_product=True
        )
        return state

    state.draft.answer_blocks = templates.product_blocks(analysis)
    state.draft.citations = templates.citations_for(analysis)
    state.draft.disclaimers = templates.disclaimers_for(
        SafetyClass.INFORMATIONAL,
        is_product=True,
        has_data_gaps=analysis.unresolved_count > 0,
    )

    # arch.md 8.6: the LLM's only job is the explanation layer. It narrates the
    # findings the rules produced; it cannot change the verdict, and _strip_
    # hallucinated + guard_out both re-check what it named. Shared with the
    # `product_scan` background job rerun so a scan that needed chemical
    # research still gets narrated (see attach_explanation's docstring).
    from packages.chains.explain import attach_explanation

    for completion in attach_explanation(state.draft.answer_blocks, analysis):
        state.telemetry.token_costs.append(completion.to_cost("product_explain"))

    if analysis.unresolved_count:
        state.flags.data_gaps.append(
            DataGap(
                field="ingredients",
                why_it_matters=(
                    f"{analysis.unresolved_count} of {len(analysis.ingredients)} ingredients "
                    "are not in the knowledge base yet, so they are not part of this assessment"
                ),
                how_to_supply="a clearer photo of the panel usually resolves misread names",
            )
        )
    return state


def _load_attachment_bytes(state: ConversationState, session: Session) -> list[bytes]:
    """Resolve attachment handles to bytes. Failures degrade, never raise."""
    from packages.storage.blobs import BlobStore

    store = BlobStore(session)
    images: list[bytes] = []

    for attachment in state.input.attachments:
        blob = store.get(attachment.attachment_id, user_id=state.request.user_id)
        if blob is None:
            logger.warning(
                "attachment %s not found for user %s",
                attachment.attachment_id,
                state.request.user_id,
            )
            state.flags.degraded_sources.append(f"attachment:{attachment.attachment_id}")
            continue
        try:
            images.append(blob.read())
        except OSError as exc:
            logger.warning("could not read blob %s: %s", blob.blob_id, exc)
            state.flags.degraded_sources.append(f"attachment:{attachment.attachment_id}")

    return images


def restaurant_analyzer(state: ConversationState, session: Session) -> ConversationState:
    place_id = (state.input.client_hints or {}).get("place_id")
    job_id = JobRepository(session).enqueue(
        job_type=JobType.RESTAURANT_INVESTIGATION,
        payload={"query": state.input.text or place_id, "place_id": place_id},
        user_id=state.request.user_id,
        priority=150,
    )
    state.draft.answer_blocks = [
        templates.job_pending_block("restaurant_1", [job_id], "that place")
    ]
    return state


# -- compose / guard_out / persist -----------------------------------------


def compose(state: ConversationState, session: Session) -> ConversationState:
    """Render blocks into a payload. Discovers no new facts."""
    payload = AnswerPayload(
        blocks=list(state.draft.answer_blocks),
        citations=list(state.draft.citations),
        disclaimers=list(state.draft.disclaimers),
        data_gaps=list(state.flags.data_gaps),
        confidence=state.route.confidence if state.route else 0.0,
    )

    if state.flags.data_gaps and payload.confidence > 0.5:
        payload.confidence = 0.5
        payload.confidence_reason = "some context sections were unavailable"

    payload.route_debug = {
        "label": str(state.route.label.value) if state.route else None,
        "stage": str(state.route.stage.value) if state.route else None,
        "rationale": state.route.rationale if state.route else None,
        "cache": str(state.telemetry.cache_status.value),
        "sections_read": state.context.sections_read() if state.context else [],
    }
    state.payload = payload

    # Dev-only visibility: one line per turn showing what was asked and what
    # was actually said back, regardless of which branch produced it.
    answer_preview = " | ".join(b.text for b in payload.blocks if b.text)
    logger.info(
        "turn %s Q: %r A: %r",
        state.request.turn_id,
        state.input.text[:200],
        answer_preview[:300],
    )
    return state


def guard_out(state: ConversationState, session: Session) -> ConversationState:
    """arch.md 4.3: verifies, never silently rewrites facts.

    The claim-vs-citation and allergen checks need the analyzer's structured
    findings; what is enforceable now is that a cited block exists for every
    citation and that nothing empty ships.
    """
    if state.payload is None:
        return state

    block_ids = {b.block_id for b in state.payload.blocks}
    for citation in state.payload.citations:
        dangling = [b for b in citation.supports_block_ids if b not in block_ids]
        if dangling:
            logger.warning("citation %s references missing blocks %s", citation.citation_id, dangling)
            citation.supports_block_ids = [
                b for b in citation.supports_block_ids if b in block_ids
            ]

    if not state.payload.blocks:
        state.payload.blocks = [
            templates.text_block(
                "empty_1", "I don't have an answer for that yet. Could you rephrase it?"
            )
        ]
        state.payload.confidence = 0.0
        state.payload.confidence_reason = "no blocks were produced"

    _normalize_list_formatting(state)
    _verify_product_claims(state)
    _verify_entailment(state)
    return state


# A list marker: a bare integer, a period, then real whitespace. Requiring
# whitespace after the period (not just "\d+\.") is what keeps this from
# ever matching an ordinary decimal like "7.5 mg" -- there, the period is
# followed immediately by another digit, not a space.
_LIST_MARKER_RE = re.compile(r"(?<!\d)(\d{1,3})\.\s+")


def _normalize_list_formatting(state: ConversationState, min_run_length: int = 3) -> None:
    """Deterministic fix for a known model quirk, not a formatting request
    the prompt alone has been able to guarantee: asked for a long numbered
    list, the model starts one item per line, then partway through collapses
    into dense runs like "11. X. 12. Y. 13. Z." crammed onto a single line --
    even with an explicit instruction not to (seen live: a 50-item list
    stayed one-per-line for items 1-10, then ran the rest together).

    This finds any run of at least `min_run_length` CONSECUTIVE integers
    (N, N+1, N+2, ...), each followed by ". ", and forces a line break before
    every one that is not already at the start of a line. A stray "25." that
    just happens to end an ordinary sentence is never, by itself, part of
    such a run -- two or three coincidental, perfectly sequential numbers in
    unrelated sentences are not a pattern that happens in real prose -- so
    this never touches ordinary paragraphs, only genuine numbered lists.
    """
    if state.payload is None:
        return

    for block in state.payload.blocks:
        if block.type is not BlockType.TEXT or not block.text:
            continue
        block.text = _renumber_crammed_list(block.text, min_run_length)


def _renumber_crammed_list(text: str, min_run_length: int = 3) -> str:
    matches = list(_LIST_MARKER_RE.finditer(text))
    if len(matches) < min_run_length:
        return text

    numbers = [int(m.group(1)) for m in matches]
    in_run = [False] * len(matches)
    run_start = 0
    for i in range(1, len(numbers) + 1):
        if i == len(numbers) or numbers[i] != numbers[i - 1] + 1:
            if i - run_start >= min_run_length:
                for j in range(run_start, i):
                    in_run[j] = True
            run_start = i

    if not any(in_run):
        return text

    pieces: list[str] = []
    cursor = 0
    for match, listy in zip(matches, in_run):
        start = match.start()
        chunk = text[cursor:start]
        if listy and chunk and not chunk.endswith("\n"):
            # Drop a trailing space before the break so it doesn't become a
            # line that starts with a leading space.
            chunk = chunk.rstrip(" ") + "\n"
        pieces.append(chunk)
        cursor = start
    pieces.append(text[cursor:])
    return "".join(pieces)


def _verify_entailment(state: ConversationState) -> None:
    """arch.md 4.4: check each claim against the spans cited for it.

    Unsupported sentences are not silently deleted — that would leave prose
    that no longer says what it set out to. They downgrade confidence and are
    recorded, so a persistently unfaithful branch shows up in the metrics
    rather than disappearing.
    """
    if state.payload is None or state.route is None:
        return

    # Only branches that fetched evidence can be checked against it.
    if state.route.label not in (RouteLabel.PERSONAL, RouteLabel.RESEARCH):
        return

    evidence: list[str] = []
    for candidate in state.candidates.cache_hits:
        if candidate.get("kind") == "tool_evidence":
            evidence.extend(candidate.get("evidence") or [])

    if not evidence:
        return

    prose = "\n".join(
        b.text for b in state.payload.blocks if b.text and b.type is BlockType.TEXT
    )
    if not prose.strip():
        return

    from packages.chains.verify import ClaimVerifier

    verifier = ClaimVerifier()
    report = verifier.verify(prose, evidence)
    for completion in verifier.costs:
        state.telemetry.token_costs.append(completion.to_cost("claim_verify"))

    if not report.checked:
        return

    penalty = report.confidence_penalty
    if penalty > 0:
        state.payload.confidence = round(max(0.0, state.payload.confidence * (1 - penalty)), 3)
        state.payload.confidence_reason = (
            f"{len(report.unsupported)} of "
            f"{len(report.supported) + len(report.partial) + len(report.unsupported)} "
            "statements were not supported by the data fetched"
        )

    if report.unsupported:
        logger.warning(
            "unsupported claims in turn %s: %s",
            state.request.turn_id,
            " | ".join(s[:80] for s in report.unsupported[:3]),
        )
        state.flags.safety_flags.append(
            SafetyFlag(
                kind=SafetyFlagKind.UNSUPPORTED_CLAIM,
                detail=f"{len(report.unsupported)} sentence(s) not entailed by fetched data",
                severity=Severity.MODERATE,
            )
        )


def _verify_product_claims(state: ConversationState) -> None:
    """arch.md 8.6: verify every ingredient the prose names appears in the
    structured findings, and that the verdict matches the enum the rules chose.

    This is the check that makes the LLM explanation layer safe to add. It runs
    now, before that layer exists, so the guarantee is in place first rather
    than retrofitted around a model that has already shipped.
    """
    analysis = state.candidates.analyzer_result
    if analysis is None or state.payload is None:
        return

    verdict_block = next(
        (b for b in state.payload.blocks if b.type is BlockType.HAZARD_BADGE), None
    )
    if verdict_block is not None:
        claimed = verdict_block.data.get("verdict")
        expected = str(analysis.verdict.value)
        if claimed != expected:
            logger.error(
                "guard_out: verdict %r does not match the rules' %r; correcting",
                claimed,
                expected,
            )
            verdict_block.data["verdict"] = expected
            state.flags.safety_flags.append(
                SafetyFlag(
                    kind=SafetyFlagKind.UNSUPPORTED_CLAIM,
                    detail=f"verdict was {claimed!r}, rules produced {expected!r}",
                    severity=Severity.HIGH,
                )
            )

    # Every name the prose uses must come from the panel we actually read.
    # Uses the exact same fallback as the rendered table (product_blocks) —
    # two independent copies of "display_name or raw_token" previously
    # disagreed the moment one of them learned about bare-number display
    # names and the other didn't, flagging every unresolved E-number row as
    # an unsupported claim.
    from packages.product.e_numbers import effective_display_name

    known = {effective_display_name(i).lower() for i in analysis.ingredients if i.raw_token}
    table_block = next(
        (b for b in state.payload.blocks if b.type is BlockType.INGREDIENT_TABLE), None
    )
    if table_block is not None:
        for row in table_block.data.get("rows", []):
            name = str(row.get("name", "")).lower()
            if name and name not in known:
                logger.error("guard_out: ingredient table names unknown %r", name)
                state.flags.safety_flags.append(
                    SafetyFlag(
                        kind=SafetyFlagKind.UNSUPPORTED_CLAIM,
                        detail=f"ingredient {name!r} is not in the structured findings",
                        severity=Severity.HIGH,
                    )
                )


def _store_cache_entry(
    key,
    payload,
    *,
    category: Optional[str],
    route_label: str,
    locale: str,
    embedding,
    model_id: str,
    has_safety_flags: bool,
    turn_id: str,
) -> None:
    """Writes the cache row on its own connection and transaction, entirely
    separate from the request's main session. See persist()'s own comment
    for why: a SAVEPOINT on the shared session was tried first and proved
    unsafe under a genuine deadlock, which rolls back the whole transaction
    server-side, not just the savepoint. A separate connection means this
    can fail in whatever way InnoDB likes without any chance of touching a
    real write made earlier in the same request.
    """
    from packages.storage.db import get_session_factory

    cache_session = get_session_factory()()
    try:
        CacheService(cache_session).store(
            key,
            payload,
            category=category,
            route_label=route_label,
            locale=locale,
            embedding=embedding,
            model_id=model_id,
            has_safety_flags=has_safety_flags,
        )
        cache_session.commit()
    except Exception:
        cache_session.rollback()
        logger.warning(
            "turn %s: cache store failed, continuing without caching it",
            turn_id,
            exc_info=True,
        )
    finally:
        cache_session.close()


def persist(state: ConversationState, session: Session) -> ConversationState:
    """Cache, log the turn, write traces. Runs after the response is assembled."""
    if state.payload is None:
        return state

    settings = get_settings()

    # arch.md 7.3: a cache hit is not re-stored, and flagged turns never cache.
    # Scan turns never cache either (see _is_scan_turn). A pending-confirmation
    # turn's answer is just as transient-correct-only-right-now as a cache
    # read of one would be wrong (see cache_probe) — never store it either,
    # or the NEXT "yes save it" (for a different staged token) would read
    # this one back.
    if (
        state.telemetry.cache_status is CacheTier.MISS
        and state.route is not None
        and not _is_scan_turn(state)
        and not state.flags.has_pending_confirmation
    ):
        if state.route.label not in (RouteLabel.UNSAFE, RouteLabel.OFF_TOPIC):
            key = _cache_key_for(state)
            category = state.route.category

            # Store the query vector alongside, so a later paraphrase can find
            # this entry through L3 (arch.md 7.1).
            embedding = None
            if state.route.label is not RouteLabel.SMALLTALK:
                from packages.chains.embeddings import embed_query

                embedding = embed_query(state.input.text)

            # Caching is a pure optimisation — the answer above was already
            # computed successfully by this point. Two near-simultaneous
            # requests for the same question (a double-tap, a client retry)
            # upsert the same cache row and can deadlock in InnoDB; that must
            # never turn a good answer into a 500, and — seen live in
            # production — must never risk a real write made earlier in this
            # same request (e.g. a user-confirmed confirm_pending_write).
            #
            # A SAVEPOINT was tried here first, on the theory that it isolates
            # just this one statement. A real deadlock disproved that: InnoDB
            # resolves a deadlock by rolling back the VICTIM'S WHOLE
            # TRANSACTION, not just the active savepoint, so the subsequent
            # "ROLLBACK TO SAVEPOINT" itself failed with "SAVEPOINT ... does
            # not exist" — the savepoint was already gone, server-side, along
            # with everything else in that transaction. This turn happened to
            # have no other pending write to lose, but the next one might.
            #
            # A separate connection is what actually guarantees isolation: a
            # deadlock on its own transaction cannot touch the main request's
            # transaction at all, regardless of how the server resolves it.
            _store_cache_entry(
                key,
                state.payload,
                category=str(category.value) if category else None,
                route_label=str(state.route.label.value),
                locale=_cache_locale_for(state),
                embedding=embedding,
                model_id=settings.models.large_model,
                has_safety_flags=bool(state.flags.safety_flags),
                turn_id=state.request.turn_id,
            )

    conversation = ConversationRepository(session)
    conversation.append_turn(
        turn_id=state.request.turn_id,
        session_id=state.request.session_id,
        user_id=state.request.user_id,
        role="user",
        content=state.input.text,
    )
    conversation.append_turn(
        turn_id=f"{state.request.turn_id}:a",
        session_id=state.request.session_id,
        user_id=state.request.user_id,
        role="assistant",
        content=state.payload.rendered_text(),
        payload=state.payload.model_dump(mode="json", exclude={"route_debug"}),
        route_label=str(state.route.label.value) if state.route else None,
        route_stage=str(state.route.stage.value) if state.route else None,
        route_confidence=state.route.confidence if state.route else None,
        cache_tier=str(state.telemetry.cache_status.value),
        tokens_in=sum(c.prompt_tokens for c in state.telemetry.token_costs),
        tokens_out=sum(c.completion_tokens for c in state.telemetry.token_costs),
        cost_usd=state.telemetry.total_usd,
    )

    _enqueue_profile_capture(state, session)
    return state


def _enqueue_profile_capture(state: ConversationState, session: Session) -> None:
    """Queue background capture of health facts the user just stated.

    Gated by a cheap regex first (`may_contain_profile_data`) so a greeting
    does not put an LLM call behind every turn — only messages that actually
    look like a first-person statement about something concrete get a job.

    Idempotent on turn_id: a retried request cannot enqueue the work twice.
    Never allowed to fail the turn — the answer has already been produced, and
    losing a background capture is not worth turning a good response into a
    500.

    Runs on its own connection and transaction, same reasoning and the same
    real incident as _store_cache_entry: a SAVEPOINT on the shared session
    does not actually isolate this from the request's other writes under a
    genuine InnoDB deadlock, which rolls back the whole transaction
    server-side — in this function's position (the very last thing persist()
    does), that would mean losing the two conversation-turn rows just written
    above it, not merely this job. `job.user_id` carries no foreign key, so
    writing it before the main transaction's new user row (if any) commits is
    safe — the worker will not pick the job up until long after this request
    has committed anyway.
    """
    from packages.chains.capture import may_contain_profile_data

    if not may_contain_profile_data(state.input.text):
        return

    from packages.storage.db import get_session_factory

    job_session = get_session_factory()()
    try:
        JobRepository(job_session).enqueue(
            JobType.PROFILE_CAPTURE,
            {
                "user_id": state.request.user_id,
                "session_id": state.request.session_id,
                "turn_id": state.request.turn_id,
                "messages": [{"role": "user", "content": state.input.text}],
            },
            user_id=state.request.user_id,
            priority=200,  # behind anything the user is waiting on
            idempotency_key=f"capture:{state.request.turn_id}",
        )
        job_session.commit()
    except Exception:
        job_session.rollback()
        logger.exception("could not enqueue profile capture for turn %s", state.request.turn_id)
    finally:
        job_session.close()
