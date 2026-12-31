"""The schema version in the database file: a current file skips migration, a newer one is refused."""

from __future__ import annotations

import hashlib
import inspect
import sqlite3

import pytest

from cabildo import doctor, store

# The fingerprint of ``SCHEMA`` plus ``_migrate`` for each ``SCHEMA_VERSION``.
FINGERPRINTS = {
    1: "047864c775415695",
    2: "7dafb1b7bb6e9763",
    3: "ab0d8c4cb04525d7",
    4: "c194c40224404408",
    5: "ee63e01260720775",
    6: "aba27f0af8d559b7",
    7: "0b53cdec8c113c7b",
    8: "55610ccffbc7bb93",
    9: "18c03e7273ac9ead",
    10: "6197a69989ec8418",
    11: "1ab2ee202fad1df8",
    12: "47f1e771f472d746",
    13: "c7a1c71705fba073",
    14: "ac2cfe696b774b8a",
    15: "332f7b0c7395c6a0",
    16: "3d83a7396bf34218",
    17: "166042f05eca6295",
    18: "fa47ab553826a22d",
    19: "2c5771290af86598",
    20: "5228d1fc4206eb4a",
    21: "f7018db7050b840b",
}


def _fingerprint() -> str:
    source = store.SCHEMA + inspect.getsource(store._migrate)
    return hashlib.sha256(source.encode()).hexdigest()[:16]


def _version(path) -> int:
    c = sqlite3.connect(path)
    try:
        return c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()


def test_a_change_to_schema_or_migrate_needs_a_version_bump():
    assert store.SCHEMA_VERSION in FINGERPRINTS, "add the new version to FINGERPRINTS"
    assert FINGERPRINTS[store.SCHEMA_VERSION] == _fingerprint(), (
        "SCHEMA or _migrate changed: raise store.SCHEMA_VERSION by one, "
        f"and add {_fingerprint()!r} for it to FINGERPRINTS"
    )


def test_a_new_database_is_stamped_with_the_version(home):
    store.connect().close()
    assert _version(store.db_path()) == store.SCHEMA_VERSION


def test_an_old_database_is_migrated_once_and_stamped(home):
    path = store.db_path()
    old = store.connect()
    old.execute("DROP INDEX idx_sessions_tag")
    old.execute("ALTER TABLE sessions DROP COLUMN tag")  # the shape of an older bus
    old.execute("PRAGMA user_version = 0")
    old.commit()
    old.close()
    assert _version(path) == 0
    conn = store.connect()
    try:
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    finally:
        conn.close()
    assert "tag" in columns
    assert _version(path) == store.SCHEMA_VERSION


def test_a_database_at_the_current_version_is_not_migrated_again(home, monkeypatch):
    store.connect().close()

    def boom(*_args: object) -> None:
        raise AssertionError("migrated a current database")

    monkeypatch.setattr(store, "_migrate", boom)
    store.connect().close()


def test_a_newer_database_is_refused_and_left_alone(home):
    store.connect().close()
    path = store.db_path()
    _set(path, user_version=store.SCHEMA_VERSION + 1, application_id=store.SCHEMA_VERSION + 1)
    with pytest.raises(store.SchemaTooNew, match="Upgrade cabildo"):
        store.connect()
    assert _version(path) == store.SCHEMA_VERSION + 1


def test_stamping_never_lowers_a_version(home):
    conn = store.connect()
    conn.execute(f"PRAGMA user_version = {store.SCHEMA_VERSION + 4}")
    conn.commit()
    store._stamp(conn)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION + 4
    conn.close()


def test_doctor_says_to_upgrade_for_a_newer_database(home):
    store.connect().close()
    _set(
        store.db_path(),
        user_version=store.SCHEMA_VERSION + 1,
        application_id=store.SCHEMA_VERSION + 1,
    )
    check = doctor.check_db()
    assert check.status == doctor.FAIL
    assert "Upgrade cabildo" in check.detail


def test_doctor_shows_the_schema_version(home):
    assert f"schema {store.SCHEMA_VERSION}" in doctor.check_db().detail


def _set(path, **pragmas: int) -> None:
    raw = sqlite3.connect(path)
    for name, value in pragmas.items():
        raw.execute(f"PRAGMA {name} = {value}")
    raw.commit()
    raw.close()


def test_a_new_database_records_the_oldest_reader(home):
    store.connect().close()
    raw = sqlite3.connect(store.db_path())
    assert raw.execute("PRAGMA application_id").fetchone()[0] == store.SCHEMA_MIN_READER
    raw.close()


def test_a_newer_database_that_an_older_cabildo_can_read_is_opened_as_it_is(home):
    store.connect().close()
    _set(
        store.db_path(), user_version=store.SCHEMA_VERSION + 1, application_id=store.SCHEMA_VERSION
    )
    store.connect().close()  # no SchemaTooNew
    assert _version(store.db_path()) == store.SCHEMA_VERSION + 1  # and not lowered


def test_a_database_that_needs_a_newer_reader_is_refused_and_leaves_the_caller_running(home):
    store.connect().close()
    _set(
        store.db_path(),
        user_version=store.SCHEMA_VERSION + 1,
        application_id=store.SCHEMA_VERSION + 1,
    )
    with pytest.raises(sqlite3.Error, match="needs a cabildo that reads schema"):
        store.connect()  # a ``sqlite3.Error``: the callers that survive an unreadable bus survive it


def test_a_database_with_no_oldest_reader_needs_the_version_it_carries(home):
    store.connect().close()
    _set(store.db_path(), user_version=store.SCHEMA_VERSION + 1, application_id=0)
    with pytest.raises(store.SchemaTooNew, match="Upgrade cabildo"):
        store.connect()


def test_a_schema_8_database_is_upgraded_to_the_intent_priority_columns(home):
    store.connect().close()
    raw = sqlite3.connect(store.db_path())
    raw.executescript(
        "DROP INDEX IF EXISTS idx_intents_pending;"
        "ALTER TABLE intents DROP COLUMN priority;"
        "ALTER TABLE intents DROP COLUMN priority_by;"
        "ALTER TABLE intents DROP COLUMN priority_at;"
    )
    raw.execute("PRAGMA user_version = 8")
    raw.commit()
    raw.close()
    conn = store.connect()  # the base schema must not name a column that only the migration adds
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(intents)")}
    conn.close()
    assert {"priority", "priority_by", "priority_at"} <= cols
    assert _version(store.db_path()) == store.SCHEMA_VERSION
