import pytest

from app.persistence.dburl import (
    UnsafeDatabaseUrlError,
    redact_database_url,
    validate_database_url,
)

POOLER_SESSION = "postgresql://app.abcdefgh:pw@aws-0-us-east-1.pooler.supabase.com:5432/postgres"
POOLER_TXN = "postgresql://app.abcdefgh:pw@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
DIRECT = "postgresql://postgres:pw@db.abcdefgh.supabase.co:5432/postgres"


def test_prod_accepts_session_pooler():
    assert validate_database_url(POOLER_SESSION, "prod") == POOLER_SESSION


@pytest.mark.parametrize("url", [DIRECT, POOLER_TXN])
def test_prod_rejects_direct_host_and_transaction_pooler(url):
    with pytest.raises(UnsafeDatabaseUrlError):
        validate_database_url(url, "prod")


def test_dev_and_test_allow_local_postgres():
    local = "postgresql://postgres:postgres@localhost:5432/db"
    assert validate_database_url(local, "dev") == local
    assert validate_database_url(DIRECT, "test") == DIRECT


@pytest.mark.parametrize("url", ["mysql://u:p@h/db", "postgresql:///nohost"])
def test_rejects_wrong_scheme_or_missing_host(url):
    with pytest.raises(UnsafeDatabaseUrlError):
        validate_database_url(url, "dev")


def test_redaction_hides_password():
    redacted = redact_database_url(POOLER_SESSION)
    assert "pw" not in redacted.split("@")[0]
    assert ":***@" in redacted
