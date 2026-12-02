import random
import threading
import time
import uuid

import psycopg
import pytest
from psycopg import errors

from app.persistence.migrate import (
    Migration,
    MigrationError,
    apply_migrations,
    load_migrations,
    pending_versions,
)

from .conftest import insert_batch, insert_lead, insert_submission

pytestmark = pytest.mark.integration


def test_migrations_are_idempotent(conn):
    migrations = load_migrations()
    assert apply_migrations(conn, migrations) == []
    assert pending_versions(conn, migrations) == []


def test_edited_applied_migration_is_rejected(conn):
    original = load_migrations()[0]
    tampered = Migration(original.version, original.name, original.sql + "\n-- edited\n")
    with pytest.raises(MigrationError, match="checksum mismatch"):
        apply_migrations(conn, [tampered])


def test_check_constraints_reject_unknown_enum_values(conn):
    with pytest.raises(errors.CheckViolation):
        insert_lead(conn, lead_status="MAYBE")
    with pytest.raises(errors.CheckViolation):
        insert_lead(conn, source="sms")
    with pytest.raises(errors.CheckViolation):
        insert_lead(conn, confidence_score=1.5)


def test_fingerprint_is_unique(conn):
    fp = "a" * 64
    insert_lead(conn, fingerprint=fp)
    with pytest.raises(errors.UniqueViolation):
        insert_lead(conn, fingerprint=fp)


def test_only_one_active_pipeline_run_per_lead(conn):
    lead = insert_lead(conn)
    sub = insert_submission(conn, lead)
    sql = (
        "INSERT INTO app.pipeline_runs (lead_id, submission_id, trigger, status, correlation_id) "
        "VALUES (%s, %s, 'INGEST', %s, 'c')"
    )
    conn.execute(sql, (lead, sub, "PROCESSING"))
    with pytest.raises(errors.UniqueViolation):
        conn.execute(sql, (lead, sub, "PENDING"))
    conn.execute("UPDATE app.pipeline_runs SET status = 'COMPLETED' WHERE lead_id = %s", (lead,))
    conn.execute(sql, (lead, sub, "PENDING"))  # allowed once the previous run is terminal


def test_job_requires_matching_reference(conn):
    with pytest.raises(errors.CheckViolation):
        conn.execute(
            "INSERT INTO app.job_queue (job_type, max_attempts, idempotency_key) "
            "VALUES ('DELIVER_WEBHOOK', 3, 'k')"
        )


def test_duplicate_flag_matches_reason(conn):
    lead = insert_lead(conn)
    with pytest.raises(errors.CheckViolation):
        conn.execute(
            "INSERT INTO app.submissions (lead_id, source, raw_text, fingerprint, channel, "
            "is_duplicate) VALUES (%s, 'email', 'x', %s, 'API', true)",
            (lead, "b" * 64),
        )


def test_backend_role_cannot_rewrite_append_only_history(conn):
    lead = insert_lead(conn)
    sub = insert_submission(conn, lead)
    run = conn.execute(
        "INSERT INTO app.pipeline_runs (lead_id, submission_id, trigger, correlation_id) "
        "VALUES (%s, %s, 'INGEST', 'c') RETURNING id",
        (lead, sub),
    ).fetchone()[0]
    with conn.transaction():
        conn.execute("SET LOCAL ROLE app_backend")
        conn.execute(
            "INSERT INTO app.extraction_results (pipeline_run_id, outcome, data) "
            "VALUES (%s, 'VALID', '{}')",
            (run,),
        )
        conn.execute("UPDATE app.leads SET summary = 'ok' WHERE id = %s", (lead,))
    for statement in (
        "UPDATE app.extraction_results SET data = '{\"x\":1}'",
        "UPDATE app.submissions SET raw_text = 'rewritten'",
        "DELETE FROM app.leads",
        "UPDATE app.audit_events SET outcome = 'x'",
    ):
        with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
            conn.execute("SET LOCAL ROLE app_backend")
            conn.execute(statement)


def test_rls_hides_rows_from_roles_without_policy(conn):
    insert_lead(conn)
    conn.execute(
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon_probe') "
        "THEN CREATE ROLE anon_probe NOLOGIN; END IF; END $$"
    )
    conn.execute("GRANT USAGE ON SCHEMA app TO anon_probe")
    conn.execute("GRANT SELECT ON app.leads TO anon_probe")
    with conn.transaction():
        conn.execute("SET LOCAL ROLE anon_probe")
        assert conn.execute("SELECT count(*) FROM app.leads").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM app.leads").fetchone()[0] > 0


def test_batch_event_sequence_is_gap_free_and_commit_ordered(db_url):
    """C-09: concurrent writers to one batch must never let a reader observe a gap."""
    with psycopg.connect(db_url, autocommit=True) as setup:
        batch_id = insert_batch(setup)

    writers, events_per_writer = 6, 5
    stop = threading.Event()
    gaps: list[list[int]] = []
    errors_seen: list[BaseException] = []

    def writer() -> None:
        try:
            with psycopg.connect(db_url) as c:
                for _ in range(events_per_writer):
                    with c.transaction():
                        c.execute(
                            "SELECT app.append_batch_event(%s, 'row.completed', '{}'::jsonb)",
                            (batch_id,),
                        )
                        time.sleep(random.uniform(0, 0.02))  # hold the seq before committing
        except BaseException as exc:  # surfaced in the main thread
            errors_seen.append(exc)

    def reader() -> None:
        with psycopg.connect(db_url, autocommit=True) as c:
            while not stop.is_set():
                seqs = [
                    r[0]
                    for r in c.execute(
                        "SELECT seq FROM app.batch_events WHERE batch_id = %s ORDER BY seq",
                        (batch_id,),
                    )
                ]
                if seqs != list(range(1, len(seqs) + 1)):
                    gaps.append(seqs)

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    threads = [threading.Thread(target=writer) for _ in range(writers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stop.set()
    reader_thread.join()

    assert not errors_seen
    assert not gaps, f"reader observed a gap: {gaps[0]}"
    with psycopg.connect(db_url) as c:
        final = [
            r[0]
            for r in c.execute(
                "SELECT seq FROM app.batch_events WHERE batch_id = %s ORDER BY seq", (batch_id,)
            )
        ]
        assert final == list(range(1, writers * events_per_writer + 1))
        assert (
            c.execute("SELECT event_seq FROM app.batches WHERE id = %s", (batch_id,)).fetchone()[0]
            == writers * events_per_writer
        )


def test_append_batch_event_rejects_unknown_batch(conn):
    with pytest.raises(errors.ForeignKeyViolation):
        conn.execute(
            "SELECT app.append_batch_event(%s, 'batch.started', '{}'::jsonb)", (uuid.uuid4(),)
        )
