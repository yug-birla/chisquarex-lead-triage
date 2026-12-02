import pytest

from app.domain.intake import RAW_TEXT_MAX_CHARS, IntakeValidationError, validate_intake


def test_ps_example_is_valid():
    req = validate_intake({"source": "email", "raw_text": "Hi, I'm Rohan from Acme."})
    assert req.source == "email"
    assert req.raw_text == "Hi, I'm Rohan from Acme."
    assert req.external_id is None


def test_raw_text_is_preserved_exactly():
    text = "  line one\r\nline two  "
    assert validate_intake({"source": "dm", "raw_text": text}).raw_text == text


@pytest.mark.parametrize(
    "payload",
    [
        {"source": "email"},  # missing
        {"source": "email", "raw_text": None},
        {"source": "email", "raw_text": ""},
        {"source": "email", "raw_text": "   \n\t "},
        {"source": "email", "raw_text": 123},
        {"source": "email", "raw_text": ["hello"]},
        {"source": "email", "raw_text": {"text": "hello"}},
        {"source": "email", "raw_text": True},
    ],
)
def test_invalid_raw_text_returns_400(payload):
    with pytest.raises(IntakeValidationError) as info:
        validate_intake(payload)
    assert info.value.code == "INVALID_RAW_TEXT"
    assert info.value.http_status == 400


def test_raw_text_error_takes_precedence_over_source_error():
    with pytest.raises(IntakeValidationError) as info:
        validate_intake({"source": "fax"})
    assert info.value.code == "INVALID_RAW_TEXT"


@pytest.mark.parametrize("payload", [None, [], "text", 5])
def test_non_object_body_is_invalid_json(payload):
    with pytest.raises(IntakeValidationError) as info:
        validate_intake(payload)
    assert info.value.code == "INVALID_JSON"


def test_raw_text_length_limit():
    assert validate_intake({"source": "form", "raw_text": "a" * RAW_TEXT_MAX_CHARS})
    with pytest.raises(IntakeValidationError) as info:
        validate_intake({"source": "form", "raw_text": "a" * (RAW_TEXT_MAX_CHARS + 1)})
    assert info.value.code == "RAW_TEXT_TOO_LONG"
    assert info.value.http_status == 413


@pytest.mark.parametrize("source", [" Email ", "FORM", "dm", "transcript"])
def test_source_is_case_insensitive_and_trimmed(source):
    assert validate_intake({"source": source, "raw_text": "x"}).source == source.strip().lower()


@pytest.mark.parametrize("source", [None, "", "sms", 1, ["email"]])
def test_invalid_source(source):
    payload = {"raw_text": "x"} if source is None else {"source": source, "raw_text": "x"}
    with pytest.raises(IntakeValidationError) as info:
        validate_intake(payload)
    assert info.value.code == "INVALID_SOURCE"
    assert info.value.details == {"allowed": ["email", "form", "dm", "transcript"]}


def test_external_id_rules():
    assert (
        validate_intake({"source": "email", "raw_text": "x", "external_id": " A-1 "}).external_id
        == "A-1"
    )
    assert (
        validate_intake({"source": "email", "raw_text": "x", "external_id": "  "}).external_id
        is None
    )
    for bad in (7, "x" * 129, "bad\nid"):
        with pytest.raises(IntakeValidationError) as info:
            validate_intake({"source": "email", "raw_text": "x", "external_id": bad})
        assert info.value.code == "INVALID_EXTERNAL_ID"


def test_unknown_fields_are_ignored():
    assert validate_intake({"source": "email", "raw_text": "x", "status": "AUTO_QUALIFIED"})
