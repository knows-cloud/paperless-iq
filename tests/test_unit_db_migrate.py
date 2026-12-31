"""Unit tests for the startup Alembic migration runner.

Covers the three database states the runner must handle on boot:
  1. Brand-new DB              → build the schema, stamp head.
  2. Pre-Alembic DB            → sentinel table exists, no alembic_version → stamp.
  3. Half-stamped/wedged DB    → alembic_version table exists but is *empty*.

State 3 is the regression: SQLite's non-transactional DDL means a first
migration that crashes can leave an empty alembic_version table. A naive
"stamp only when the table is absent" check then lets ``upgrade`` re-run the
baseline CREATE TABLEs against the existing schema, crash-looping the app.
"""

from __future__ import annotations

import sqlite3
import threading

import pytest
from alembic import command

import backend.database as database
import backend.db_migrate as db_migrate


def _run_migrations(migrate=db_migrate._run_migrations_sync) -> None:
    """Run the migration sync routine in a worker thread, as production does.

    ``run_migrations`` dispatches ``_run_migrations_sync`` via run_in_executor, so
    Alembic's internal ``asyncio.run`` always executes on a loop-less worker
    thread. Calling it directly from the test's main thread instead would churn
    the event loop that pytest-asyncio manages for other tests. Mirroring the
    production threading keeps this test from polluting later async tests.
    """
    error: dict[str, BaseException] = {}

    def target() -> None:
        try:
            migrate()
        except BaseException as exc:  # noqa: BLE001 — re-raised on the main thread
            error["exc"] = exc

    thread = threading.Thread(target=target)
    thread.start()
    thread.join()
    if "exc" in error:
        raise error["exc"]


@pytest.fixture
def temp_db(tmp_path, monkeypatch):
    """Point both the runner and Alembic's env at an isolated temp SQLite file."""
    db_path = tmp_path / "piq.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    monkeypatch.setattr(database, "DATABASE_URL", url)
    monkeypatch.setattr(db_migrate, "DATABASE_URL", url)
    return db_path


def _current_revision(db_path) -> str | None:
    con = sqlite3.connect(db_path)
    try:
        row = con.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
        return row[0] if row else None
    finally:
        con.close()


def _table_names(db_path) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


# Head of the migration chain (001 → … → 015).
_HEAD_REVISION = "015"


def test_fresh_db_migrates_to_head(temp_db):
    _run_migrations()

    assert _current_revision(temp_db) == _HEAD_REVISION
    # A core table from the initial migration must exist.
    assert "document_tracking" in _table_names(temp_db)


def test_pre_alembic_db_is_stamped_not_recreated(temp_db):
    # A pre-Alembic database has the full application schema but no
    # alembic_version bookkeeping. Build the real schema, then drop the
    # alembic_version table to simulate that state.
    _run_migrations()
    con = sqlite3.connect(temp_db)
    con.execute(
        "INSERT INTO document_tracking (document_id, first_seen_at, embedding_stored) "
        "VALUES (4242, '2024-01-01 00:00:00', 0)"
    )
    con.execute("DROP TABLE alembic_version")
    con.commit()
    con.close()

    _run_migrations()  # must adopt the schema, not re-create/ALTER it

    assert _current_revision(temp_db) == _HEAD_REVISION
    # The pre-existing row survived — tables were stamped, not recreated.
    con = sqlite3.connect(temp_db)
    try:
        rows = con.execute(
            "SELECT document_id FROM document_tracking WHERE document_id = 4242"
        ).fetchall()
    finally:
        con.close()
    assert rows == [(4242,)]


def test_empty_alembic_version_is_restamped(temp_db):
    """Regression: an existing schema with an empty alembic_version must re-stamp,
    not re-run the baseline migration."""
    # Build the full schema and stamp head…
    _run_migrations()
    # …then wedge it: table exists but holds no revision row.
    con = sqlite3.connect(temp_db)
    con.execute("DELETE FROM alembic_version")
    con.commit()
    con.close()
    assert _current_revision(temp_db) is None

    # Second boot must recover cleanly rather than crash on CREATE TABLE / ALTER.
    _run_migrations()

    assert _current_revision(temp_db) == _HEAD_REVISION


@pytest.mark.parametrize("revision", ["010", "011", "012", "013", "014"])
def test_unstamped_schema_still_gets_the_newer_columns(temp_db, revision):
    _run_migrations()
    _run_migrations(lambda: command.downgrade(db_migrate._alembic_config(), revision))
    con = sqlite3.connect(temp_db)
    con.execute("DELETE FROM alembic_version")
    con.commit()
    con.close()

    _run_migrations()

    assert _current_revision(temp_db) == _HEAD_REVISION
    con = sqlite3.connect(temp_db)
    try:
        columns = [r[1] for r in con.execute("PRAGMA table_info(suggestions)")]
    finally:
        con.close()
    assert columns.count("created") == 1
    assert columns.count("confidence_json") == 1
    assert {"contract_documents", "contract_field_writes", "contract_proposals"} <= _table_names(temp_db)


def test_existing_database_gets_the_contract_table_and_keeps_its_rows(temp_db):
    _run_migrations()
    _run_migrations(lambda: command.downgrade(db_migrate._alembic_config(), "012"))
    assert "contract_documents" not in _table_names(temp_db)
    con = sqlite3.connect(temp_db)
    con.execute(
        "INSERT INTO document_tracking (document_id, first_seen_at, embedding_stored) "
        "VALUES (4242, '2024-01-01 00:00:00', 0)"
    )
    con.commit()
    con.close()

    _run_migrations()

    assert _current_revision(temp_db) == _HEAD_REVISION
    assert "contract_documents" in _table_names(temp_db)
    con = sqlite3.connect(temp_db)
    try:
        assert con.execute("SELECT document_id FROM document_tracking").fetchall() == [(4242,)]
    finally:
        con.close()
