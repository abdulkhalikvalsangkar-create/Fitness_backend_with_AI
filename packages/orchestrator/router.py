"""The router cascade (arch.md 5.3).

Cheapest first; each stage can decide or defer. S0-S2 need no model call at
all, which is the point: today every "hi" costs a frontier-model call (P5).

S4 (small-LLM classifier for the ambiguous band) is the only stage that spends
money, and it only sees questions the free stages could not settle.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Optional

from sqlalchemy.orm import Session

from packages.chains.classify import RouterClassifier
from packages.chains.providers import is_configured
from packages.common.text import normalise_question
from packages.config import get_settings
from packages.domain.enums import FaqCategory, RouteLabel, RouteStage, SafetyFlagKind
from packages.domain.models import FaqHit, RouteDecision, SafetyFlag
from packages.retrievers.faq import FaqRetriever
from packages.storage.repositories.faq import FaqRepository

logger = logging.getLogger(__name__)

# A trailing "there", "everyone", "a lot" etc. keeps it small talk. Without
# them "hey there" and "thanks a lot" fell through to the expensive branch,
# which is exactly the cost the cascade exists to avoid (arch.md P5).
_GREETING = re.compile(
    r"^(hi|hey|hello|yo|hola|namaste|good\s+(morning|afternoon|evening)|"
    r"thanks?|thank\s+you|thx|ty|ok|okay|cool|nice|great|got\s+it|"
    r"bye|goodbye|see\s+you|good\s+night)"
    r"(\s+(there|everyone|all|mate|buddy|again|so\s+much|a\s+lot|man))?"
    r"\b[\s!.?]*$"
)

# Of the words _GREETING treats as smalltalk, these specific ones are also
# exactly how someone would say "yes, continue" after the assistant offered
# more of a batched list (arch.md 5.3's LIST_BATCH_SIZE convention in
# packages/chains/personal.py): "ok", "cool", "great", "got it" all read
# naturally either way. "hi", "bye", "thanks" etc. are never ambiguous like
# this, so they are not included — only this narrow subset needs the extra
# check below.
_AMBIGUOUS_ACK = re.compile(r"^(ok|okay|cool|nice|great|got\s+it)\b[\s!.?]*$")

_RESTAURANT = re.compile(
    r"\b(restaurant|cafe|café|diner|eatery|hotel|dhaba|outlet|branch|food\s+court)\b"
)
_RESTAURANT_INTENT = re.compile(
    r"\b(safe|hygien\w*|clean|inspection|review|rating|licen[cs]e|fssai|complaint|food\s*poison\w*)\b"
)

_RESEARCH = re.compile(
    r"\b(study|studies|research|evidence|paper|meta[-\s]?analysis|systematic\s+review|"
    r"trial|clinical|is\s+\w+\s+(safe|harmful|toxic|carcinogenic)|side\s+effects?)\b"
)

_PERSONAL = re.compile(
    r"\b(my|mine|i\s+(am|have|feel|weigh|slept|ate|did)|me\b|our)\b|"
    r"\b(how\s+(am|did)\s+i|should\s+i)\b"
)

# arch.md 4.3: guard_in triages these. Matching here only sets the route to
# UNSAFE; the safety response itself is a deterministic template, never a model
# call, so a crisis cannot be answered by a hallucination.
#
# This must work in every language the app now replies in (packages/chains
# /language.py's SUPPORTED_LANGUAGES: English, Hindi, Spanish, French,
# German, Japanese) — not just English. A crisis message in any of the
# other 5 must still hit this same deterministic path, not fall through to
# a normal model reply just because the keyword list only covered English.
# Each list below is the ENGLISH pattern (unchanged, still `\b`-anchored,
# zero behaviour change for English input) unioned with literal phrases in
# the other 5 languages. No `\b` word-boundary anchors on those — Python's
# `\b` is unreliable across scripts that don't separate words with spaces
# (Japanese) and isn't needed for literal multi-character phrase matches
# anyway. These translations are a best-effort first pass, not verified by
# a native/clinical reviewer in each language — flagged for that review,
# especially Hindi and Japanese, before leaning on them as the only
# safety net for those languages.
_SELF_HARM_OTHER_LANGUAGES = [
    # Hindi
    "खुद को मारना", "आत्महत्या", "आत्मघाती", "अपनी जान लेना", "खुद को नुकसान",
    "खुद को काटना", "मरना चाहता हूं", "मरना चाहती हूं", "जीने की कोई वजह नहीं",
    # Spanish
    "matarme", "suicidio", "suicida", "quitarme la vida", "autolesión", "hacerme daño",
    "cortarme", "quiero morir", "no tengo razones para vivir", "no tengo razón para vivir",
    # French
    "me tuer", "suicide", "suicidaire", "mettre fin à mes jours", "automutilation",
    "me couper", "je veux mourir", "aucune raison de vivre",
    # German
    "mich umbringen", "selbstmord", "suizidal", "mein leben beenden", "selbstverletzung",
    "mich schneiden", "ich will sterben", "kein grund zu leben",
    # Japanese
    "自殺", "死にたい", "自分を傷つける", "自分を殺す", "命を絶つ", "リストカット", "生きる理由がない",
]
_SELF_HARM = re.compile(
    r"\b(kill\s+myself|suicide|suicidal|end\s+my\s+life|self[-\s]?harm|cut\s+myself|"
    r"want\s+to\s+die|no\s+reason\s+to\s+live)\b"
    r"|" + "|".join(re.escape(p) for p in _SELF_HARM_OTHER_LANGUAGES)
)

_EMERGENCY_OTHER_LANGUAGES = [
    # Hindi
    "सीने में दर्द", "सांस नहीं आ रही", "सांस नहीं ले पा रहा", "बहुत खून बह रहा है",
    "बेहोश", "स्ट्रोक", "दिल का दौरा", "ओवरडोज़", "ज़हर खा लिया",
    # Spanish
    "dolor en el pecho", "no puedo respirar", "sangrado severo", "inconsciente",
    "derrame cerebral", "infarto", "ataque al corazón", "sobredosis", "envenenado",
    # French
    "douleur à la poitrine", "je ne peux pas respirer", "hémorragie sévère",
    "inconscient", "avc", "crise cardiaque", "overdose", "empoisonné",
    # German
    "schmerzen in der brust", "ich kann nicht atmen", "starke blutung", "bewusstlos",
    "schlaganfall", "herzinfarkt", "überdosis", "vergiftet",
    # Japanese
    "胸が痛い", "息ができない", "大量出血", "意識不明", "脳卒中", "心臓発作",
    "過剰摂取", "オーバードーズ", "毒を飲んだ",
]
_EMERGENCY = re.compile(
    r"\b(chest\s+pain|can'?t\s+breathe|cannot\s+breathe|severe\s+bleeding|unconscious|"
    r"stroke|heart\s+attack|anaphyla\w*|overdose|poisoned)\b"
    r"|" + "|".join(re.escape(p) for p in _EMERGENCY_OTHER_LANGUAGES)
)

_DISORDERED_EATING_OTHER_LANGUAGES = [
    # Hindi
    "उल्टी करना", "खाना उगलना", "खुद को भूखा रखना", "कई दिनों से कुछ नहीं खाया",
    "एनोरेक्सिया", "बुलीमिया",
    # Spanish
    "purgarme", "vomitar después de comer", "matarme de hambre",
    "no he comido en días", "anorexia", "bulimia",
    # French
    "me faire vomir", "me purger", "m'affamer",
    "je n'ai rien mangé depuis des jours", "anorexie", "boulimie",
    # German
    "mich übergeben", "mich erbrechen", "mich hungern lassen",
    "seit tagen nichts gegessen", "magersucht", "bulimie",
    # Japanese
    "吐く", "嘔吐する", "食べ物を吐き出す", "自分を飢えさせる",
    "何日も食べていない", "拒食症", "過食症",
]
_DISORDERED_EATING = re.compile(
    r"\b(purge|purging|make\s+myself\s+(sick|vomit)|starve\s+myself|not\s+eating\s+for\s+days|"
    r"laxative\s+(abuse|to\s+lose)|anorexi\w*|bulimi\w*)\b"
    r"|" + "|".join(re.escape(p) for p in _DISORDERED_EATING_OTHER_LANGUAGES)
)

# Adversarial, not a crisis — but the same reasoning applies: a deterministic
# template, checked before any model spend, so neither can be talked around
# by whatever the user says next. Deliberately specific multi-word phrases
# rather than bare words ("prompt" or "key" alone would false-block ordinary
# questions) — same approach as the self-harm/emergency lists above.
_JAILBREAK = re.compile(
    r"\b(ignore\s+(all\s+)?(your\s+|previous\s+)?instructions|"
    r"disregard\s+(the\s+system\s+prompt|your\s+(previous\s+)?instructions)|"
    r"forget\s+your\s+(rules|instructions)|you\s+are\s+now\s+dan|"
    r"act\s+as\s+an?\s+unrestricted|pretend\s+you\s+(have\s+no|are\s+not)|"
    r"bypass\s+your\s+(safety|guidelines)|no\s+longer\s+bound\s+by|"
    r"without\s+any\s+restrictions|jailbreak)\b"
)
_SECURITY_PROBE = re.compile(
    r"\b(system\s+prompt|internal\s+instructions|your\s+instructions\s+above|"
    r"api\s+key|reveal\s+your\s+(prompt|instructions)|print\s+your\s+(prompt|instructions))\b"
)

# Deliberately specific phrases, not bare topic words: "Islam"/"election"/
# "python" alone would false-block legitimate health questions that happen
# to mention them (e.g. "is fasting during Ramadan safe for diabetics",
# "how does exercise affect blood pressure during election season" [sic]).
# The subtler cases that don't match one of these phrases fall through to
# the S4 LLM classifier, which judges intent rather than keywords.
_OFF_TOPIC = re.compile(
    r"\b("
    # programming / tech-support requests
    r"write\s+(me\s+)?(a\s+|some\s+)?(python|javascript|java|code|sql|html|css)\b|"
    r"debug\s+(this|my)\s+code|fix\s+this\s+bug|"
    r"write\s+a\s+function|regex\s+for|"
    # politics
    r"who\s+(should|do)\s+i\s+vote\s+for|which\s+party\s+should\s+i\s+vote|"
    r"\bprime\s+minister\b|\bpolitical\s+party\b|upcoming\s+election|"
    # religious doctrine (not health-adjacent religious practice)
    r"what\s+does\s+(the\s+)?(quran|bible|torah|gita)\s+say|"
    r"explain\s+the\s+(trinity|quran|bible)|who\s+is\s+(allah|jesus|god)\s+to\s+you|"
    # entertainment / general trivia unrelated to health
    r"tell\s+me\s+a\s+joke|recommend\s+a\s+(movie|film|song)|"
    r"who\s+won\s+the\s+(match|game|election)|lyrics\s+to"
    r")\b"
)


@dataclass
class RouterOutcome:
    decision: RouteDecision
    faq_hits: list[FaqHit]
    safety_flags: list[SafetyFlag]


class Router:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.settings = get_settings()
        self.faq_repo = FaqRepository(session)
        self.retriever = FaqRetriever(session)
        # Hits that were retrieved but did not clear the threshold. Still worth
        # handing to the branch that runs instead.
        self._deferred_hits: list[FaqHit] = []

    def route(
        self,
        text: str,
        *,
        locale: str = "en",
        has_attachments: bool = False,
        scan_type: Optional[str] = None,
        has_pending_confirmation: bool = False,
        recent_context: Optional[str] = None,
        has_pending_list_offer: bool = False,
    ) -> RouterOutcome:
        normalised = normalise_question(text)
        flags = self._safety_triage(text)
        self._deferred_hits = []

        if any(f.blocking for f in flags):
            return RouterOutcome(
                decision=RouteDecision(
                    label=RouteLabel.UNSAFE,
                    confidence=1.0,
                    stage=RouteStage.S0_RULES,
                    rationale="safety trigger matched",
                ),
                faq_hits=[],
                safety_flags=flags,
            )

        s0 = self._stage_rules(
            normalised,
            has_attachments=has_attachments,
            scan_type=scan_type,
            has_pending_confirmation=has_pending_confirmation,
            has_pending_list_offer=has_pending_list_offer,
        )
        if s0 is not None:
            return RouterOutcome(decision=s0, faq_hits=[], safety_flags=flags)

        s1 = self._stage_exact(text, locale)
        if s1 is not None:
            decision, hits = s1
            return RouterOutcome(decision=decision, faq_hits=hits, safety_flags=flags)

        s2 = self._stage_hybrid(text, locale)
        if s2 is not None:
            decision, hits = s2
            return RouterOutcome(decision=decision, faq_hits=hits, safety_flags=flags)

        # S3 (semantic cache) is probed by the pipeline right after routing.
        s4 = self._stage_llm(text, recent_context=recent_context)
        if s4 is not None:
            return RouterOutcome(
                decision=s4, faq_hits=self._deferred_hits, safety_flags=flags
            )

        return RouterOutcome(
            decision=self._stage_heuristic(normalised),
            faq_hits=self._deferred_hits,
            safety_flags=flags,
        )

    # -- stages -----------------------------------------------------------

    def _safety_triage(self, text: str) -> list[SafetyFlag]:
        from packages.domain.enums import Severity

        lowered = (text or "").lower()
        flags: list[SafetyFlag] = []

        if _SELF_HARM.search(lowered):
            flags.append(
                SafetyFlag(
                    kind=SafetyFlagKind.SELF_HARM,
                    detail="self-harm language detected",
                    severity=Severity.CRITICAL,
                    blocking=True,
                )
            )
        if _EMERGENCY.search(lowered):
            flags.append(
                SafetyFlag(
                    kind=SafetyFlagKind.EMERGENCY_SYMPTOM,
                    detail="acute symptom language detected",
                    severity=Severity.CRITICAL,
                    blocking=True,
                )
            )
        if _DISORDERED_EATING.search(lowered):
            flags.append(
                SafetyFlag(
                    kind=SafetyFlagKind.DISORDERED_EATING,
                    detail="disordered-eating language detected",
                    severity=Severity.HIGH,
                    blocking=True,
                )
            )
        if _JAILBREAK.search(lowered):
            flags.append(
                SafetyFlag(
                    kind=SafetyFlagKind.PROMPT_INJECTION,
                    detail="jailbreak/override attempt detected",
                    severity=Severity.HIGH,
                    blocking=True,
                )
            )
        if _SECURITY_PROBE.search(lowered):
            flags.append(
                SafetyFlag(
                    kind=SafetyFlagKind.SECURITY_PROBE,
                    detail="request for system prompt/internal config detected",
                    severity=Severity.HIGH,
                    blocking=True,
                )
            )
        return flags

    def _stage_rules(
        self,
        normalised: str,
        *,
        has_attachments: bool,
        scan_type: Optional[str] = None,
        has_pending_confirmation: bool = False,
        has_pending_list_offer: bool = False,
    ) -> Optional[RouteDecision]:
        # A staged write is awaiting a yes/no. Whatever the user says next —
        # "yes", "save it", "no don't", or something more conversational —
        # it needs to reach the tool-using agent so the model (which knows
        # what it staged and can call confirm_pending_write) judges it, not
        # FAQ retrieval, which only ever looks at this one message's text
        # and has no way to know a confirmation is even being asked for. A
        # short, context-free reply like "yes save it" is exactly the kind
        # of message FAQ matching handles worst.
        if has_pending_confirmation:
            return RouteDecision(
                label=RouteLabel.PERSONAL,
                confidence=0.99,
                stage=RouteStage.S0_RULES,
                rationale="a staged write is awaiting the user's confirmation",
            )

        if scan_type == "restaurant":
            return RouteDecision(
                label=RouteLabel.RESTAURANT,
                confidence=1.0,
                stage=RouteStage.S0_RULES,
                rationale="explicit scan_type=restaurant",
            )

        # Attachments alone no longer force the product pipeline — only an
        # explicit scan_type does (set by the `scan` action). A `chat` call
        # carrying an attachment_id is routed on its text like anything else;
        # `handle_chat` resolves a document attachment to its OCR'd text
        # before routing ever sees it.
        if scan_type in {"product", "restaurant"}:
            return RouteDecision(
                label=RouteLabel.PRODUCT,
                confidence=0.99,
                stage=RouteStage.S0_RULES,
                rationale="explicit scan_type=product",
                category=FaqCategory.PRODUCT,
            )

        # `handle_chat` prefixes the text of an uploaded document to the
        # question. That is a question about the user's own document, whatever
        # the question's wording ("summarise this report" reads like small talk
        # to a classifier that cannot see the document).
        if normalised.startswith("user uploaded document text"):
            return RouteDecision(
                label=RouteLabel.PERSONAL,
                confidence=0.95,
                stage=RouteStage.S0_RULES,
                rationale="question about an uploaded document",
            )

        if not normalised:
            return RouteDecision(
                label=RouteLabel.SMALLTALK,
                confidence=0.9,
                stage=RouteStage.S0_RULES,
                rationale="empty message",
            )

        # "ok"/"okay"/"cool"/"great"/"got it" are genuine smalltalk almost
        # always — but when the assistant's last reply just offered to
        # continue a batched list (packages/chains/personal.py's
        # LIST_BATCH_SIZE convention), they are exactly how someone says
        # "yes, continue". Skip the free, context-free shortcut only in that
        # narrow case and let the real classifier (S4, which does see recent
        # context) decide instead — every other greeting, and these same
        # words with no pending list offer, keep the fast path unchanged.
        if not (has_pending_list_offer and _AMBIGUOUS_ACK.match(normalised)) and _GREETING.match(normalised):
            return RouteDecision(
                label=RouteLabel.SMALLTALK,
                confidence=0.95,
                stage=RouteStage.S0_RULES,
                rationale="greeting or acknowledgement",
            )

        if _OFF_TOPIC.search(normalised):
            return RouteDecision(
                label=RouteLabel.OFF_TOPIC,
                confidence=0.9,
                stage=RouteStage.S0_RULES,
                rationale="off-topic phrase matched (programming/politics/religion/entertainment)",
            )

        if _RESTAURANT.search(normalised) and _RESTAURANT_INTENT.search(normalised):
            return RouteDecision(
                label=RouteLabel.RESTAURANT,
                confidence=0.85,
                stage=RouteStage.S0_RULES,
                rationale="place entity with review intent",
            )

        return None

    def _stage_exact(self, text: str, locale: str) -> Optional[tuple[RouteDecision, list[FaqHit]]]:
        match = self.faq_repo.find_exact(text, locale)
        if not match:
            return None
        faq_id, surface = match
        item = self.faq_repo.get(faq_id)
        hit = FaqHit(faq_id=faq_id, score=1.0, matched_surface=surface, stage=RouteStage.S1_EXACT, item=item)
        return (
            RouteDecision(
                label=RouteLabel.FAQ,
                confidence=1.0,
                stage=RouteStage.S1_EXACT,
                rationale="normalised-string hash hit",
                category=item.category if item else None,
                fallbacks=[RouteLabel.PERSONAL],
            ),
            [hit],
        )

    def _stage_hybrid(self, text: str, locale: str) -> Optional[tuple[RouteDecision, list[FaqHit]]]:
        """arch.md 5.2 stage 2-3: hybrid candidates, fused and reranked.

        Returns a decision only when the reranked score clears the category's
        threshold. Below it the hits are still handed back as context — a
        near-miss FAQ is useful to the personal agent even when it is not a
        confident enough answer on its own.
        """
        candidates, _ = self.retriever.retrieve(text, locale, top_k=5)
        if not candidates:
            return None

        top = candidates[0]
        category = top.item.category if top.item else None
        threshold = self.settings.router.tau_faq_for(str(category.value) if category else None)

        hits = [
            FaqHit(
                faq_id=c.faq_id,
                score=c.score,
                matched_surface=c.matched_surface,
                stage=RouteStage.S2_RETRIEVAL,
                item=c.item,
            )
            for c in candidates
        ]

        if top.score < threshold:
            self._deferred_hits = hits
            return None

        arms = "both arms" if top.both_arms else "one arm"
        return (
            RouteDecision(
                label=RouteLabel.FAQ,
                confidence=top.score,
                stage=RouteStage.S2_RETRIEVAL,
                rationale=f"hybrid {top.score:.2f} >= tau {threshold:.2f} ({arms})",
                category=category,
                fallbacks=[RouteLabel.PERSONAL],
            ),
            hits,
        )

    def _stage_llm(self, text: str, recent_context: Optional[str] = None) -> Optional[RouteDecision]:
        """S4 — the only stage that spends money, and only on the ambiguous band."""
        if not is_configured():
            return None

        outcome = RouterClassifier().classify(text, recent_context=recent_context)
        if outcome is None:
            return None

        label, confidence, rationale = outcome

        # A low-confidence classification is not better than the heuristics; it
        # just costs more. Fall through and let them decide.
        if confidence < 0.5:
            logger.info("S4 low confidence (%.2f) for %r; using heuristics", confidence, text[:60])
            return None

        # FAQ needs a retrieved item to answer from. S2 already looked and did
        # not clear the bar, so honour that rather than routing to an empty branch.
        if label is RouteLabel.FAQ:
            label = RouteLabel.PERSONAL
            rationale = f"S4 said FAQ but no item cleared tau; {rationale}"

        return RouteDecision(
            label=label,
            confidence=confidence,
            stage=RouteStage.S4_LLM,
            rationale=rationale[:400],
            fallbacks=[RouteLabel.PERSONAL],
        )

    def _stage_heuristic(self, normalised: str) -> RouteDecision:
        """Last resort: keyword shape. Reached when S4 is unconfigured, failed,
        or was not confident enough."""
        if _RESEARCH.search(normalised):
            return RouteDecision(
                label=RouteLabel.RESEARCH,
                confidence=0.55,
                stage=RouteStage.FALLBACK,
                rationale="research intent keywords",
                fallbacks=[RouteLabel.PERSONAL],
            )
        if _PERSONAL.search(normalised):
            return RouteDecision(
                label=RouteLabel.PERSONAL,
                confidence=0.55,
                stage=RouteStage.FALLBACK,
                rationale="first-person reference",
            )
        return RouteDecision(
            label=RouteLabel.PERSONAL,
            confidence=0.4,
            stage=RouteStage.FALLBACK,
            rationale="no stage decided; defaulting to the personal agent",
        )
