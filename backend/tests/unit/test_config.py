from pathlib import Path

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
        "supabase_url": "https://ref.supabase.co",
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


# ---------------------------------------------------------------- worker env contract (M14.1)

WORKFLOW = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "queue-worker.yml"


def worker_env(monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None, app_role="worker")


def test_missing_ci_secrets_arrive_empty_and_keep_defaults(monkeypatch):
    """GitHub passes an absent secret/variable as "": providers must stay registered."""
    s = worker_env(
        monkeypatch, APP_ENV="prod", DATABASE_URL=POOLER, GEMINI_API_KEYS="",
        GEMINI_API_KEY_1="g1", GEMINI_MODEL="", GROQ_API_KEY="q", GROQ_MODEL="",
        GROQ_REASONING_EFFORT="", DB_RUNTIME_ROLE="",
    )  # fmt: skip
    assert s.gemini_model == "gemini-3.5-flash-lite"
    assert s.groq_model == "openai/gpt-oss-120b"
    assert s.groq_reasoning_effort == "low"
    assert [alias for alias, _ in s.gemini_credentials()] == ["gemini-1"]
    assert s.groq_api_key.get_secret_value() == "q"
    assert s.llm_configured
    assert s.expected_db_role == "app_runtime"


def test_unset_models_use_verified_defaults(monkeypatch):
    s = worker_env(monkeypatch, GEMINI_API_KEY_1="g1")
    assert (s.gemini_model, s.groq_model) == ("gemini-3.5-flash-lite", "openai/gpt-oss-120b")


def test_explicit_model_override_is_respected(monkeypatch):
    s = worker_env(monkeypatch, GEMINI_MODEL="gemini-x", GROQ_MODEL="groq-y")
    assert (s.gemini_model, s.groq_model) == ("gemini-x", "groq-y")


def test_second_gemini_key_needs_multi_project_attestation(monkeypatch):
    s = worker_env(monkeypatch, GEMINI_API_KEY_1="g1", GEMINI_API_KEY_2="g2")
    assert [a for a, _ in s.gemini_credentials()] == ["gemini-1"]  # PC-04
    s = worker_env(monkeypatch, GEMINI_MULTI_PROJECT_KEYS="true")
    assert [a for a, _ in s.gemini_credentials()] == ["gemini-1", "gemini-2"]


def test_numbered_groq_keys_are_not_read(monkeypatch):
    s = worker_env(monkeypatch, GROQ_API_KEY_1="q1", GROQ_API_KEY_2="q2")
    assert s.groq_api_key is None
    assert not hasattr(s, "groq_api_key_1")


def test_worker_workflow_maps_only_supported_variables():
    import yaml

    job = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["drain"]
    env = job["env"]
    fields = {name.upper() for name in Settings.model_fields}
    assert set(env) <= fields, set(env) - fields  # nothing silently ignored
    assert env["APP_ROLE"] == "worker" and env["APP_ENV"] == "prod"
    assert env["DB_RUNTIME_ROLE"] == "app_runtime"
    assert env["DATABASE_URL"] == "${{ secrets.DATABASE_URL }}"
    assert env["GEMINI_API_KEY_1"] == "${{ secrets.GEMINI_API_KEY_1 }}"
    assert env["GROQ_API_KEY"] == "${{ secrets.GROQ_API_KEY }}"
    # Never an unconditional (possibly empty) model or list-form key; no multi-key bypass.
    for absent in ("GEMINI_MODEL", "GROQ_MODEL", "GEMINI_API_KEYS", "GEMINI_API_KEY_2",
                   "GEMINI_MULTI_PROJECT_KEYS"):  # fmt: skip
        assert absent not in env
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "GROQ_API_KEY_1" not in text and "GROQ_API_KEY_2" not in text
    override = next(s for s in job["steps"] if s.get("name") == "Optional model overrides")
    assert 'if [ -n "$GEMINI_MODEL_OVERRIDE" ]' in override["run"]
    assert 'if [ -n "$GROQ_MODEL_OVERRIDE" ]' in override["run"]


def test_factory_registers_both_providers_when_model_secrets_are_empty(monkeypatch):
    from app.llm.factory import build_gateway

    s = worker_env(
        monkeypatch, GEMINI_API_KEY_1="g1", GEMINI_MODEL="", GROQ_API_KEY="q", GROQ_MODEL=""
    )
    slots = build_gateway(s, state=None, poster=None)._slots
    assert [(type(x.adapter).__name__, [c.alias for c in x.credentials]) for x in slots] == [
        ("GeminiAdapter", ["gemini-1"]),
        ("GroqAdapter", ["default"]),
    ]


# ---------------------------------------------------------------- FRONTEND_ORIGINS allowlist

EVAL_ORIGIN = "https://chisquarex-eval.pages.dev"
SAAS_ORIGIN = "https://chisquarex-app.pages.dev"


def test_frontend_origins_allowlist_replaces_single_origin_in_production():
    settings = prod(frontend_origins=f" {EVAL_ORIGIN}, {SAAS_ORIGIN}/ ,{EVAL_ORIGIN}")
    assert settings.cors_origins == [EVAL_ORIGIN, SAAS_ORIGIN]  # normalized, deduplicated


def test_single_frontend_origin_remains_supported():
    assert prod(frontend_origin=SAAS_ORIGIN).cors_origins == [SAAS_ORIGIN]


@pytest.mark.parametrize(
    ("origins", "message"),
    [
        (f"{EVAL_ORIGIN},http://chisquarex-app.pages.dev", "https"),
        ("https://*.pages.dev", "invalid frontend origin"),
        ("*", "invalid frontend origin"),
        (f"{EVAL_ORIGIN},*", "invalid frontend origin"),
        ("https://chisquarex-eval.pages.dev/path", "invalid frontend origin"),
        ("https://chisquarex-eval.pages.dev?x=1", "invalid frontend origin"),
        ("https://user:pw@chisquarex-eval.pages.dev", "invalid frontend origin"),
        ("chisquarex-eval.pages.dev", "invalid frontend origin"),
        ("ftp://chisquarex-eval.pages.dev", "invalid frontend origin"),
        ("https://chisquarex-eval.pages.dev:99999", "invalid frontend origin"),
        ("https://chisquarex eval.pages.dev", "invalid frontend origin"),
        (" , ", "at least one origin"),
    ],
)
def test_production_rejects_unsafe_frontend_origins(origins, message):
    with pytest.raises(ValidationError) as info:
        prod(frontend_origins=origins)
    assert message in str(info.value)


def test_malformed_origins_are_rejected_outside_production_too():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, frontend_origins="https://*.example.com")


def test_local_development_origins_keep_working():
    settings = Settings(_env_file=None, frontend_origins="http://127.0.0.1:5191")
    assert settings.cors_origins == [
        "http://127.0.0.1:5191", "http://localhost:5173", "http://127.0.0.1:5173",
    ]  # fmt: skip
