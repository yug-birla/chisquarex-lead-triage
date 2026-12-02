import json

import pytest

from app.domain.extraction import (
    NULLABLE_FACT_FIELDS,
    ExtractionValidationError,
    build_fallback_extraction,
    normalize_extraction,
    parse_model_output,
)

RAW = (
    "Hey team, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to automate "
    "our invoice processing ASAP. Budget around $8k, need something live next month."
)


def envelope(**overrides):
    extracted = {
        "contact_name": "Rohan",
        "email": "rohan@acmelogistics.io",
        "company_name": "Acme Logistics",
        "company_domain": "acmelogistics.io",
        "intent": "SALES",
        "urgency": "HIGH",
        "budget": "$8k",
        "summary": "Wants invoice automation.",
        "confidence_score": 0.92,
        "missing_fields": [],
    }
    signals = {"actionable_business_request": True}
    for key, value in overrides.items():
        if key == "signals":
            signals = value
        elif value is ...:
            extracted.pop(key)
        else:
            extracted[key] = value
    return json.dumps({"extracted": extracted, "signals": signals})


def parse(**overrides):
    return parse_model_output(envelope(**overrides))


# ------------------------------------------------------------------ strict parsing


def test_valid_output_parses():
    result = parse()
    assert result.extracted.intent == "SALES"
    assert result.signals.actionable_business_request is True


@pytest.mark.parametrize("text", ["not json", "{", "", "[1, 2]", "42", "null"])
def test_invalid_json_is_categorized(text):
    with pytest.raises(ExtractionValidationError) as info:
        parse_model_output(text)
    assert info.value.category == "INVALID_JSON"


def test_code_fenced_json_is_accepted():
    assert parse_model_output(f"```json\n{envelope()}\n```").extracted.email


@pytest.mark.parametrize(
    "overrides",
    [
        {"email": ...},  # missing key
        {"summary": ...},
        {"extra_key": "x"},  # unknown key
        {"confidence_score": "0.9"},  # string, no coercion
        {"confidence_score": True},  # bool is not a number
        {"confidence_score": 1.2},
        {"confidence_score": -0.1},
        {"confidence_score": 92},  # percent instead of unit interval
        {"intent": "BUY"},
        {"intent": "sales"},  # enums are case-sensitive
        {"urgency": None},
        {"summary": "   "},
        {"summary": None},
        {"contact_name": 42},
        {"missing_fields": ["phone"]},
        {"missing_fields": "email"},
        {"budget": "x" * 301},
        {"signals": {}},
        {"signals": {"actionable_business_request": "yes"}},
    ],
)
def test_schema_violations_are_rejected(overrides):
    with pytest.raises(ExtractionValidationError) as info:
        parse(**overrides)
    assert info.value.category == "SCHEMA_INVALID"
    assert info.value.errors


def test_missing_envelope_parts_are_rejected():
    with pytest.raises(ExtractionValidationError):
        parse_model_output(json.dumps({"contact_name": "x"}))


def test_integer_confidence_within_range_is_allowed():
    assert parse(confidence_score=1).extracted.confidence_score == 1.0


# ------------------------------------------------------------------ normalization


def test_clean_extraction_needs_no_normalization():
    result = normalize_extraction(parse(), RAW)
    assert result.outcome == "VALID"
    assert result.normalizations == []
    assert result.extraction.missing_fields == []


def test_blank_strings_become_null_and_are_listed_missing():
    result = normalize_extraction(parse(budget="  ", company_name=""), RAW)
    assert result.extraction.budget is None
    assert result.extraction.company_name is None
    assert result.extraction.missing_fields == ["company_name", "budget"]


def test_missing_fields_recomputed_from_nulls():
    result = normalize_extraction(parse(budget=None, missing_fields=["email"]), RAW)
    assert result.extraction.missing_fields == ["budget"]
    codes = {n.code for n in result.normalizations}
    assert "MISSING_FIELDS_RECOMPUTED" in codes


def test_missing_fields_follow_canonical_order():
    result = normalize_extraction(
        parse(
            contact_name=None,
            email=None,
            company_name=None,
            company_domain=None,
            budget=None,
            missing_fields=["budget", "email"],
        ),
        "no facts here",
    )
    assert result.extraction.missing_fields == list(NULLABLE_FACT_FIELDS)


def test_hallucinated_email_is_nulled():
    result = normalize_extraction(parse(email="ceo@acmelogistics.io"), RAW)
    assert result.extraction.email is None
    assert "email" in result.extraction.missing_fields
    assert result.normalizations[0].code == "EMAIL_NOT_IN_SOURCE"


def test_invalid_email_syntax_is_nulled():
    result = normalize_extraction(parse(email="rohan at acmelogistics"), RAW)
    assert result.extraction.email is None
    assert result.normalizations[0].code == "EMAIL_INVALID_SYNTAX"


def test_email_is_lowercased_when_present_in_source_case_insensitively():
    raw = "Contact: Rohan@AcmeLogistics.io"
    result = normalize_extraction(parse(email="Rohan@AcmeLogistics.io"), raw)
    assert result.extraction.email == "rohan@acmelogistics.io"


def test_domain_is_normalized():
    raw = RAW + " see https://www.AcmeLogistics.io/about"
    result = normalize_extraction(parse(company_domain="https://www.AcmeLogistics.io/about"), raw)
    assert result.extraction.company_domain == "acmelogistics.io"


def test_domain_inferred_from_business_email_is_kept():
    raw = "I'm Aarav, reach me at aarav@northstar.ai"
    result = normalize_extraction(
        parse(email="aarav@northstar.ai", company_domain="northstar.ai"), raw
    )
    assert result.extraction.company_domain == "northstar.ai"


def test_invented_domain_is_nulled():
    raw = "hey do u guys build custom ai agents? reach me at doc.rahul99@gmail.com"
    result = normalize_extraction(
        parse(email="doc.rahul99@gmail.com", company_domain="rahulclinic.com"), raw
    )
    assert result.extraction.company_domain is None
    assert any(n.code == "DOMAIN_NOT_IN_SOURCE" for n in result.normalizations)


def test_free_email_provider_is_not_a_company_domain():
    raw = "reach me at doc.rahul99@gmail.com"
    result = normalize_extraction(
        parse(email="doc.rahul99@gmail.com", company_domain="gmail.com"), raw
    )
    assert result.extraction.company_domain is None
    assert any(n.code == "DOMAIN_IS_FREE_EMAIL_PROVIDER" for n in result.normalizations)


@pytest.mark.parametrize("bad", ["127.0.0.1", "localhost", "http://10.0.0.1/admin", "acme"])
def test_ip_or_single_label_domain_is_rejected(bad):
    result = normalize_extraction(parse(company_domain=bad), RAW + " " + bad)
    assert result.extraction.company_domain is None
    assert any(n.code == "DOMAIN_INVALID" for n in result.normalizations)


def test_original_model_output_is_not_mutated():
    env = parse(email="ceo@acmelogistics.io")
    normalize_extraction(env, RAW)
    assert env.extracted.email == "ceo@acmelogistics.io"


# ------------------------------------------------------------------ fallback


def test_fallback_is_schema_valid_and_fact_free():
    result = build_fallback_extraction(attempts=4, last_error_category="TIMEOUT")
    ext = result.extraction
    assert result.outcome == "FALLBACK"
    assert result.signals is None
    assert ext.intent == "UNKNOWN"
    assert ext.confidence_score == 0.0
    assert ext.missing_fields == list(NULLABLE_FACT_FIELDS)
    assert all(getattr(ext, f) is None for f in NULLABLE_FACT_FIELDS)
    assert "failed after 4 attempt(s)" in ext.summary
    assert "TIMEOUT" in ext.summary
