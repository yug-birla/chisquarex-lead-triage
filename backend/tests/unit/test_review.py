"""M13: pure review-edit validation (plan §7.5)."""

import pytest

from app.domain.review import (
    DEFAULT_REVIEWER_LABEL,
    ReviewFieldError,
    apply_edits,
    clean_reviewer_label,
)

BASE = {
    "contact_name": "Asha",
    "email": "asha@gmail.com",
    "company_name": None,
    "company_domain": None,
    "intent": "SALES",
    "urgency": "LOW",
    "budget": None,
    "summary": "Clinic wants reminders.",
    "confidence_score": 0.7,
    "missing_fields": ["company_name", "company_domain", "budget"],
}


def test_no_edits_keeps_values_and_reports_no_changes():
    r = apply_edits(BASE, None)
    assert r.final == BASE and r.changes == [] and r.unverified_fields == []


def test_edits_normalize_and_recompute_missing_fields():
    r = apply_edits(
        BASE,
        {"email": " Asha@Smile.IN ", "company_domain": "HTTPS://www.smile.in/x",
         "company_name": "  Smile   Dental ", "urgency": "high"},
    )  # fmt: skip
    assert r.final["email"] == "asha@smile.in"
    assert r.final["company_domain"] == "smile.in"
    assert r.final["company_name"] == "Smile Dental"
    assert r.final["urgency"] == "HIGH"
    assert r.final["missing_fields"] == ["budget"]
    assert r.final["confidence_score"] == 0.7
    assert r.changed_fields == ["email", "company_name", "company_domain", "urgency"]
    assert r.unverified_fields == ["email", "company_domain"]


def test_blank_clears_field():
    r = apply_edits(BASE, {"contact_name": "   "})
    assert r.final["contact_name"] is None
    assert r.final["missing_fields"][0] == "contact_name"
    assert r.changes == [{"field": "contact_name", "before": "Asha", "after": None}]


@pytest.mark.parametrize(
    ("edits", "field"),
    [
        ({"confidence_score": 1}, "confidence_score"),
        ({"missing_fields": []}, "missing_fields"),
        ({"foo": "x"}, "foo"),
        ({"email": "nope"}, "email"),
        ({"company_domain": "not a domain"}, "company_domain"),
        ({"company_domain": "yahoo.com"}, "company_domain"),
        ({"intent": "LATER"}, "intent"),
        ({"urgency": None}, "urgency"),
        ({"summary": ""}, "summary"),
        ({"budget": 3}, "budget"),
        ({"company_name": "x" * 301}, "company_name"),
    ],
)
def test_invalid_edits(edits, field):
    with pytest.raises(ReviewFieldError) as exc:
        apply_edits(BASE, edits)
    assert field in exc.value.errors


def test_reviewer_label():
    assert clean_reviewer_label(None) == DEFAULT_REVIEWER_LABEL
    assert clean_reviewer_label("  ") == DEFAULT_REVIEWER_LABEL
    assert clean_reviewer_label(" A  B ") == "A B"
    with pytest.raises(ReviewFieldError):
        clean_reviewer_label("x" * 81)
    with pytest.raises(ReviewFieldError):
        clean_reviewer_label(5)
