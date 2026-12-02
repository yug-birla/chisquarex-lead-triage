"""Table-driven tests for every PS triage condition and the approved interpretations (§3)."""

import pytest

from app.domain.enrichment import EnrichmentSummary
from app.domain.extraction import ExtractionV1, Signals, build_fallback_extraction
from app.triage import triage

RAW = "Hi, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Need invoice automation."


def ext(**overrides) -> ExtractionV1:
    base = {
        "contact_name": "Rohan",
        "email": "rohan@acmelogistics.io",
        "company_name": "Acme Logistics",
        "company_domain": "acmelogistics.io",
        "intent": "SALES",
        "urgency": "HIGH",
        "budget": "$8k",
        "summary": "Invoice automation.",
        "confidence_score": 0.92,
        "missing_fields": [],
    } | overrides
    base["missing_fields"] = [
        f
        for f in ("contact_name", "email", "company_name", "company_domain", "budget")
        if base[f] is None
    ]
    return ExtractionV1(**base)


VERIFIED_BOTH = EnrichmentSummary(
    domain_valid=True, is_free_email=False, website_live=True, website_status_code=200
)
EMAIL_ONLY = EnrichmentSummary(
    domain_valid=True, is_free_email=False, website_live=False, website_status_code=404
)
WEBSITE_ONLY = EnrichmentSummary(
    domain_valid=False, is_free_email=False, website_live=True, website_status_code=200
)
NEITHER = EnrichmentSummary(
    domain_valid=False, is_free_email=False, website_live=False, website_status_code=503
)
FREE_NO_SITE = EnrichmentSummary(domain_valid=True, is_free_email=True)
FREE_WITH_SITE = EnrichmentSummary(
    domain_valid=True, is_free_email=True, website_live=True, website_status_code=200
)
DNS_UNKNOWN = EnrichmentSummary(domain_valid=None, is_free_email=False, website_live=None)
ACTIONABLE = Signals(actionable_business_request=True)
NOT_ACTIONABLE = Signals(actionable_business_request=False)


def run(extraction=None, enrichment=VERIFIED_BOTH, signals=ACTIONABLE, raw=RAW, outcome="VALID"):
    return triage(
        raw_text=raw,
        extraction=extraction or ext(),
        signals=signals,
        outcome=outcome,
        enrichment=enrichment,
    )


# ---------------------------------------------------------------- AUTO_QUALIFIED


@pytest.mark.parametrize("intent", ["SALES", "PARTNERSHIP"])
def test_qualifying_intents_auto_qualify(intent):
    assert run(ext(intent=intent)).status == "AUTO_QUALIFIED"


def test_confidence_threshold_boundary():
    assert run(ext(confidence_score=0.75)).status == "AUTO_QUALIFIED"
    decision = run(ext(confidence_score=0.74))
    assert decision.status == "NEEDS_REVIEW"
    assert "confidence 0.74 < 0.75" in decision.reason


def test_value_just_below_threshold_is_not_rounded_up_in_reason():
    decision = run(ext(confidence_score=0.7499))
    assert decision.status == "NEEDS_REVIEW"
    assert "0.7499 < 0.75" in decision.reason


@pytest.mark.parametrize("enrichment", [EMAIL_ONLY, WEBSITE_ONLY, VERIFIED_BOTH])
def test_either_verification_path_suffices(enrichment):
    """OR, not AND: a failed alternative does not negate a successful path."""
    assert run(enrichment=enrichment).status == "AUTO_QUALIFIED"


def test_contact_name_alone_counts_as_contact_info():
    """I-01: at least one of contact_name/email."""
    assert run(ext(email=None), enrichment=WEBSITE_ONLY).status == "AUTO_QUALIFIED"


def test_email_alone_counts_as_contact_info():
    assert run(ext(contact_name=None), enrichment=EMAIL_ONLY).status == "AUTO_QUALIFIED"


def test_free_email_with_live_company_website_qualifies_per_ps_or_rule():
    assert run(enrichment=FREE_WITH_SITE).status == "AUTO_QUALIFIED"


def test_auto_qualified_reason_cites_facts():
    reason = run().reason
    assert reason.startswith("AUTO_QUALIFIED:")
    assert "confidence 0.92 >= 0.75" in reason
    assert "contact present (contact_name, email)" in reason
    assert "acmelogistics.io" in reason
    assert "HTTP 200" in reason


# ---------------------------------------------------------------- NEEDS_REVIEW


@pytest.mark.parametrize("intent", ["SUPPORT", "UNKNOWN"])
def test_non_qualifying_intents_go_to_review(intent):
    decision = run(ext(intent=intent))
    assert decision.status == "NEEDS_REVIEW"
    assert f"intent is {intent}" in decision.reason


def test_missing_contact_info_goes_to_review():
    decision = run(ext(contact_name=None, email=None), enrichment=WEBSITE_ONLY)
    assert decision.status == "NEEDS_REVIEW"
    assert "no contact information" in decision.reason


def test_free_email_without_website_goes_to_review():
    decision = run(ext(company_domain=None), enrichment=FREE_NO_SITE)
    assert decision.status == "NEEDS_REVIEW"
    assert "free provider" in decision.reason


def test_failed_enrichment_goes_to_review():
    decision = run(enrichment=NEITHER)
    assert decision.status == "NEEDS_REVIEW"
    assert "no valid MX records" in decision.reason
    assert "not live (HTTP 503)" in decision.reason


def test_unknown_dns_result_never_counts_as_verified():
    decision = run(enrichment=DNS_UNKNOWN)
    assert decision.status == "NEEDS_REVIEW"
    assert "could not be verified" in decision.reason


def test_unknown_free_email_flag_never_counts_as_verified():
    enrichment = EnrichmentSummary(domain_valid=True, is_free_email=None, website_live=False)
    assert run(enrichment=enrichment).status == "NEEDS_REVIEW"


def test_fallback_extraction_goes_to_review_not_rejection():
    """C-04: the fact-free fallback (UNKNOWN, no facts) must not hit the rejection rules."""
    fallback = build_fallback_extraction(attempts=4, last_error_category="TIMEOUT")
    decision = run(fallback.extraction, signals=None, outcome="FALLBACK", enrichment=NEITHER)
    assert decision.status == "NEEDS_REVIEW"
    assert "extraction failed" in decision.reason


def test_unknown_without_contact_or_company_but_actionable_goes_to_review():
    """Owner correction C-1: missing facts alone never reject an ambiguous inquiry."""
    bare = ext(
        intent="UNKNOWN",
        contact_name=None,
        email=None,
        company_name=None,
        company_domain=None,
        budget=None,
        confidence_score=0.4,
    )
    decision = run(
        bare,
        raw="hi, can someone call me back about pricing?",
        enrichment=EnrichmentSummary(),
        signals=ACTIONABLE,
    )
    assert decision.status == "NEEDS_REVIEW"


def test_sales_intent_is_not_rejected_even_if_model_says_not_actionable():
    """T2 only applies to UNKNOWN intent; contradictory signals go to a human."""
    decision = run(ext(intent="SALES", confidence_score=0.5), signals=NOT_ACTIONABLE)
    assert decision.status == "NEEDS_REVIEW"


def test_reason_lists_every_unmet_condition():
    decision = run(
        ext(intent="SUPPORT", confidence_score=0.3, contact_name=None, email=None),
        enrichment=NEITHER,
    )
    for fragment in ("intent is SUPPORT", "confidence 0.3 < 0.75", "no contact", "not verified"):
        assert fragment in decision.reason


# ---------------------------------------------------------------- REJECTED


def test_spam_is_rejected_even_with_perfect_facts():
    decision = run(ext(intent="SPAM"), enrichment=VERIFIED_BOTH)
    assert decision.status == "REJECTED"
    assert "SPAM" in decision.reason


def test_input_without_letters_is_rejected():
    decision = run(
        ext(intent="UNKNOWN", contact_name=None, email=None, company_name=None,
            company_domain=None, budget=None),
        raw="!!!! 1234 ????",
        signals=ACTIONABLE,
        enrichment=EnrichmentSummary(),
    )  # fmt: skip
    assert decision.status == "REJECTED"
    assert "no words" in decision.reason


def test_unicode_letters_count_as_words():
    decision = run(ext(intent="UNKNOWN"), raw="नमस्ते, मुझे जानकारी चाहिए", signals=ACTIONABLE)
    assert decision.status == "NEEDS_REVIEW"


def test_unknown_and_not_actionable_is_rejected():
    decision = run(
        ext(intent="UNKNOWN", confidence_score=0.9),
        raw="asdkj qwpeoi zmxn",
        signals=NOT_ACTIONABLE,
    )
    assert decision.status == "REJECTED"
    assert "no actionable business request" in decision.reason


def test_rejection_rules_run_before_qualification():
    decision = run(ext(intent="SPAM", confidence_score=1.0), enrichment=VERIFIED_BOTH)
    assert decision.status == "REJECTED"


# ---------------------------------------------------------------- structure


def test_rules_are_recorded_for_audit():
    decision = run()
    names = [r.rule for r in decision.rules]
    assert names[:4] == ["T0_EXTRACTION_FALLBACK", "T1_SPAM", "T1B_NO_WORDS",
                         "T2_NO_ACTIONABLE_REQUEST"]  # fmt: skip
    assert "T3_WEBSITE_VERIFIED" in names
    assert all(isinstance(r, dict) for r in decision.rules_as_json())


def test_triage_is_deterministic():
    assert run() == run()
