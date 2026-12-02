import pytest
from pydantic import ValidationError

from app.config import Settings

POOLER = "postgresql://app.ref:pw@aws-0-us-east-1.pooler.supabase.com:5432/postgres"
SECRET = "s" * 32


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    """Settings read the process environment; CI sets APP_ENV=test, so isolate every field."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def prod(**overrides):
    values = {
        "app_env": "prod",
        "database_url": POOLER,
        "operator_secret": SECRET,
        "frontend_origin": "https://leads.example.pages.dev",
    } | overrides
    return Settings(_env_file=None, **values)


def test_dev_defaults_need_no_secrets():
    settings = Settings(_env_file=None)
    assert settings.app_env == "dev"
    assert settings.database_url is None
    assert "http://localhost:5173" in settings.cors_origins


def test_valid_production_settings():
    settings = prod()
    assert settings.cors_origins == ["https://leads.example.pages.dev"]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"database_url": "postgresql://postgres:pw@db.abcdef.supabase.co:5432/postgres"},
         "IPv6-only"),
        ({"database_url": POOLER.replace(":5432", ":6543")}, "session mode"),
        ({"database_url": None}, "database_url"),
        ({"operator_secret": None}, "operator_secret"),
        ({"operator_secret": "short"}, "at least 32"),
        ({"frontend_origin": "http://leads.example.dev"}, "https"),
    ],
)  # fmt: skip
def test_production_rejects_unsafe_configuration(overrides, message):
    with pytest.raises(ValidationError) as info:
        prod(**overrides)
    assert message in str(info.value)


def test_secrets_never_appear_in_repr_or_errors():
    settings = prod(groq_api_key="gsk_supersecretvalue", gemini_api_keys="main:AIzaSECRET")
    text = repr(settings) + str(settings.model_dump())
    for secret in ("pw@", SECRET, "gsk_supersecretvalue", "AIzaSECRET"):
        assert secret not in text
    with pytest.raises(ValidationError) as info:
        prod(operator_secret="tooshort-secret-value")
    assert "tooshort-secret-value" not in str(info.value)


def test_only_one_gemini_credential_without_multi_project_attestation():
    """PC-04: keys from one project share a quota, so extra keys are ignored by default."""
    explicit = Settings(_env_file=None, gemini_api_keys="primary:AAA,second:BBB")
    assert [a for a, _ in explicit.gemini_credentials()] == ["primary"]
    indexed = Settings(_env_file=None, gemini_api_key_1="AAA", gemini_api_key_2="BBB")
    assert [a for a, _ in indexed.gemini_credentials()] == ["gemini-1"]
    attested = Settings(
        _env_file=None, gemini_api_key_1="AAA", gemini_api_key_2="BBB",
        gemini_multi_project_keys=True,
    )  # fmt: skip
    assert [a for a, _ in attested.gemini_credentials()] == ["gemini-1", "gemini-2"]


def test_gemini_credentials_parsing():
    settings = Settings(
        _env_file=None, gemini_api_keys="primary:AAA, BBB ,,", gemini_multi_project_keys=True
    )
    creds = settings.gemini_credentials()
    assert [alias for alias, _ in creds] == ["primary", "key2"]
    assert creds[0][1].get_secret_value() == "AAA"
    assert creds[1][1].get_secret_value() == "BBB"


def test_llm_configured_requires_key_and_model():
    assert not Settings(_env_file=None).llm_configured
    assert not Settings(_env_file=None, gemini_api_keys="a:k", gemini_model=None).llm_configured
    assert Settings(_env_file=None, gemini_api_keys="a:k").llm_configured  # verified default model
    assert Settings(_env_file=None, groq_api_key="k", groq_model="m").llm_configured
