"""Deterministic triage (PS §2.4, AD-13, plan §12.4). Pure function: no I/O, no LLM.

Rule order:
  T0  extraction fell back (providers failed)                  -> NEEDS_REVIEW
  T1  intent == SPAM                                           -> REJECTED
  T1b raw text contains no letters at all                      -> REJECTED (gibberish)
  T2  intent == UNKNOWN and model says no actionable request   -> REJECTED (gibberish/irrelevant)
  T3  SALES/PARTNERSHIP, confidence >= 0.75, contact present,
      and (verified business email OR live company website)    -> AUTO_QUALIFIED
  T4  everything else                                          -> NEEDS_REVIEW

Missing contact/company information alone never rejects a lead (owner correction C-1).
The LLM never supplies the status; it only supplies facts that these rules read.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from app.domain.enrichment import EnrichmentSummary
from app.domain.extraction import ExtractionV1, Signals

AUTO_QUALIFY_CONFIDENCE = 0.75
QUALIFYING_INTENTS = ("SALES", "PARTNERSHIP")

Status = Literal["AUTO_QUALIFIED", "NEEDS_REVIEW", "REJECTED"]


@dataclass(frozen=True)
class RuleResult:
    rule: str
    passed: bool
    detail: str

    def as_dict(self) -> dict[str, object]:
        return {"rule": self.rule, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class TriageDecision:
    status: Status
    reason: str
    rules: list[RuleResult] = field(default_factory=list)

    def rules_as_json(self) -> list[dict[str, object]]:
        return [r.as_dict() for r in self.rules]


def triage(
    *,
    raw_text: str,
    extraction: ExtractionV1,
    signals: Signals | None,
    outcome: Literal["VALID", "FALLBACK"],
    enrichment: EnrichmentSummary,
) -> TriageDecision:
    rules: list[RuleResult] = []

    # T0 - safe fallback must reach a human (PS §2.2), never the rejection rules.
    fallback = outcome == "FALLBACK"
    rules.append(RuleResult("T0_EXTRACTION_FALLBACK", fallback, f"extraction outcome {outcome}"))
    if fallback:
        return TriageDecision(
            "NEEDS_REVIEW",
            "NEEDS_REVIEW: automated extraction failed, so no facts were extracted; "
            "manual review required.",
            rules,
        )

    # T1 - spam.
    is_spam = extraction.intent == "SPAM"
    rules.append(RuleResult("T1_SPAM", is_spam, f"intent {extraction.intent}"))
    if is_spam:
        return TriageDecision("REJECTED", "REJECTED: intent classified as SPAM.", rules)

    # T1b - deterministic gibberish: not a single letter in the input.
    no_letters = not any(ch.isalpha() for ch in raw_text)
    rules.append(
        RuleResult(
            "T1B_NO_WORDS",
            no_letters,
            "input contains no letters" if no_letters else "input contains words",
        )
    )
    if no_letters:
        return TriageDecision("REJECTED", "REJECTED: input contains no words (gibberish).", rules)

    # T2 - gibberish/irrelevant: UNKNOWN intent AND explicitly no actionable business request.
    actionable = signals.actionable_business_request if signals is not None else None
    not_actionable = extraction.intent == "UNKNOWN" and actionable is False
    rules.append(
        RuleResult(
            "T2_NO_ACTIONABLE_REQUEST",
            not_actionable,
            f"intent {extraction.intent}, actionable_business_request={actionable}",
        )
    )
    if not_actionable:
        return TriageDecision(
            "REJECTED",
            "REJECTED: intent UNKNOWN and no actionable business request was found "
            "(gibberish or irrelevant input).",
            rules,
        )

    # T3 - exact PS auto-qualification conjunction.
    intent_ok = extraction.intent in QUALIFYING_INTENTS
    confidence = extraction.confidence_score
    confidence_ok = confidence >= AUTO_QUALIFY_CONFIDENCE
    contact_fields = [f for f in ("contact_name", "email") if getattr(extraction, f) is not None]
    contact_ok = bool(contact_fields)
    email_verified = (
        extraction.email is not None
        and enrichment.is_free_email is False
        and enrichment.domain_valid is True
    )
    website_verified = enrichment.website_live is True
    verified = email_verified or website_verified

    rules.extend(
        [
            RuleResult("T3_INTENT", intent_ok, f"intent {extraction.intent}"),
            RuleResult(
                "T3_CONFIDENCE",
                confidence_ok,
                f"confidence {_fmt(confidence)} {'>=' if confidence_ok else '<'} "
                f"{_fmt(AUTO_QUALIFY_CONFIDENCE)}",
            ),
            RuleResult(
                "T3_CONTACT",
                contact_ok,
                f"contact fields present: {', '.join(contact_fields) or 'none'}",
            ),
            RuleResult(
                "T3_BUSINESS_EMAIL_VERIFIED", email_verified, _email_detail(extraction, enrichment)
            ),
            RuleResult(
                "T3_WEBSITE_VERIFIED", website_verified, _website_detail(extraction, enrichment)
            ),
        ]
    )

    if intent_ok and confidence_ok and contact_ok and verified:
        paths = []
        if email_verified:
            paths.append(f"business email ({_email_detail(extraction, enrichment)})")
        if website_verified:
            paths.append(f"live website ({_website_detail(extraction, enrichment)})")
        return TriageDecision(
            "AUTO_QUALIFIED",
            f"AUTO_QUALIFIED: intent {extraction.intent}, confidence {_fmt(confidence)} >= "
            f"{_fmt(AUTO_QUALIFY_CONFIDENCE)}, contact present ({', '.join(contact_fields)}), "
            f"verified via {' and '.join(paths)}.",
            rules,
        )

    # T4 - everything else goes to a human, with every unmet condition named.
    unmet: list[str] = []
    if not intent_ok:
        unmet.append(
            f"intent is {extraction.intent} (auto-qualification requires SALES or PARTNERSHIP)"
        )
    if not confidence_ok:
        unmet.append(f"confidence {_fmt(confidence)} < {_fmt(AUTO_QUALIFY_CONFIDENCE)}")
    if not contact_ok:
        unmet.append("no contact information (contact_name and email are missing)")
    if not verified:
        unmet.append(
            "sender not verified: "
            f"{_email_detail(extraction, enrichment)}; {_website_detail(extraction, enrichment)}"
        )
    return TriageDecision("NEEDS_REVIEW", "NEEDS_REVIEW: " + "; ".join(unmet) + ".", rules)


def _email_detail(extraction: ExtractionV1, enrichment: EnrichmentSummary) -> str:
    if extraction.email is None:
        return "no email extracted"
    domain = enrichment.email_domain or extraction.email.rsplit("@", 1)[-1]
    if enrichment.is_free_email is True:
        return f"email uses a free provider ({domain})"
    if enrichment.domain_valid is True:
        if enrichment.is_free_email is False:
            return f"email domain {domain} has valid MX records and is not a free provider"
        return f"email domain {domain} has valid MX records but free-provider check unavailable"
    if enrichment.domain_valid is False:
        return f"email domain {domain} has no valid MX records"
    return f"email domain {domain} could not be verified (DNS lookup failed)"


def _website_detail(extraction: ExtractionV1, enrichment: EnrichmentSummary) -> str:
    if extraction.company_domain is None:
        return "no company domain to check"
    domain = extraction.company_domain
    code = enrichment.website_status_code
    if enrichment.website_live is True:
        return f"{domain} is live (HTTP {code})"
    if enrichment.website_live is False:
        return f"{domain} is not live ({f'HTTP {code}' if code else 'no response'})"
    return f"{domain} website check did not run"


def _fmt(value: float) -> str:
    # Enough precision that a value just under the threshold never prints as the threshold.
    return f"{value:.6g}"
