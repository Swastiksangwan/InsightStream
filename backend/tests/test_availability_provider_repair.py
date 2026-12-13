"""Synthetic tests for a rollback-only historical repair rehearsal."""

import pytest
from sqlalchemy import text

from availability_repair_rehearsal import rehearse
from analytics.scripts.refresh import repair_availability_614 as repair
from analytics.scripts.refresh.repair_availability_614 import EXPECTED, MOVIES, REMOVE
from analytics.scripts.ingestion.availability_snapshot import SnapshotError, digest


def rows(conn):
    return {name: conn.execute(text(f"SELECT to_jsonb(t) FROM public.{name} t ORDER BY to_jsonb(t)::text")).scalars().all()
            for name in ("content_availability", "content_availability_fetch_state", "platforms")}


@pytest.fixture
def historical(db_session):
    conn = db_session.connection()
    conn.execute(text("UPDATE platforms SET name='Fixture JioHotstar' WHERE name='JioHotstar'"))
    conn.execute(text("INSERT INTO platforms(id,name,platform_type) VALUES (65,'JioHotstar','ott'),(80,'VI movies and tv','ott')"))
    for cid, name, tmdb in MOVIES:
        conn.execute(text("INSERT INTO content(id,title,content_type,tmdb_id) VALUES (:id,:title,'movie',:tmdb)"),
                     {"id": cid, "title": name, "tmdb": tmdb})
        conn.execute(text("INSERT INTO external_ids(content_id,source_name,external_id) VALUES (:id,'tmdb',:tmdb)"),
                     {"id": cid, "tmdb": str(tmdb)})
    conn.execute(text("""INSERT INTO content_availability(id,content_id,platform_id,display_priority,
        source_name,region_code,source_provider_id,availability_type,source_url,fetched_at,updated_at)
        VALUES (:id,:content_id,:platform_id,:display_priority,:source_name,:region_code,:source_provider_id,
                :availability_type,:source_url,:fetched_at,:updated_at)"""), EXPECTED)
    conn.execute(text("""INSERT INTO content_availability(content_id,platform_id,region_code,source_name,
        source_provider_id,availability_type) VALUES (1,65,'IN','tmdb','2336','streaming'),
        (1,80,'IN','tmdb','614','streaming')"""))
    return conn, conn.execute(text("SELECT current_database()")).scalar_one()


def test_only_reviewed_duplicates_removed_and_repeat_refused(historical):
    conn, target = historical
    before = rows(conn)
    with conn.begin_nested() as probe:
        assert rehearse(conn, target) == digest(EXPECTED)
        expected = [r for r in before["content_availability"] if r["id"] not in REMOVE]
        after = rows(conn)
        assert after == {**before, "content_availability": expected}
        with pytest.raises(SnapshotError, match="changed"):
            rehearse(conn, target)
        assert rows(conn) == after
        probe.rollback()
    assert rows(conn) == before


@pytest.mark.parametrize("change", [
    "UPDATE content_availability SET updated_at=now() WHERE id=2082",
    "UPDATE content_availability SET display_priority=2 WHERE id=2081",
    "DELETE FROM content_availability WHERE id=1524",
    "UPDATE content_availability SET source_provider_id='2336' WHERE id=1803",
    "UPDATE platforms SET name='Incorrect' WHERE id=65",
    "UPDATE external_ids SET external_id='9876543' WHERE content_id=183",
    """INSERT INTO content_availability_fetch_state(content_id,region_code,source_name,last_attempted_at,last_status)
       VALUES(167,'IN','tmdb',now(),'failed')""",
])
def test_repair_drift_aborts_both_rows(historical, change):
    conn, target = historical
    conn.execute(text(change))
    before = rows(conn)
    with pytest.raises(SnapshotError, match="changed"), conn.begin_nested():
        rehearse(conn, target)
    assert rows(conn) == before


def test_repair_interruption_rolls_back(historical):
    conn, target = historical
    before = rows(conn)
    with pytest.raises(RuntimeError, match="interrupted"), conn.begin_nested():
        rehearse(conn, target)
        raise RuntimeError("interrupted")
    assert rows(conn) == before


def test_rehearsal_rejects_development_before_sql():
    with pytest.raises(SnapshotError, match="isolated"):
        rehearse(None, "insightstream_db")


@pytest.mark.parametrize("missing", ["confirm_database", "approval_sha256", "backup_manifest", "database"])
def test_operational_repair_requires_explicit_inputs(missing, tmp_path):
    from argparse import Namespace

    args = Namespace(action="apply", database=repair.TARGET, confirm_database=repair.TARGET,
                     approval_sha256="0" * 64, backup_manifest=tmp_path / "missing", evidence_dir=tmp_path)
    setattr(args, missing, None)
    with pytest.raises(SnapshotError, match="Exact development target"):
        repair.run(args)


def test_operational_repair_rejects_modified_evidence(tmp_path):
    from argparse import Namespace

    (tmp_path / "167-IN.snapshot.json").write_text("{}")
    with pytest.raises(SnapshotError, match="evidence changed"):
        repair.run(Namespace(action="preview", database=repair.TARGET, evidence_dir=tmp_path))


def test_operational_review_drift_and_rollback(historical):
    conn, _ = historical
    # Exercise the actual 2,515-row precondition without copying catalog data.
    conn.execute(text("""INSERT INTO content_availability
        (id,content_id,platform_id,region_code,source_name,source_provider_id,availability_type)
        SELECT 10000+n,1,65,'IN','synthetic-' || n,'2336','streaming'
        FROM generate_series(1,2515-(SELECT count(*)::int FROM content_availability)) n"""))
    expected = repair._review(conn)
    assert expected["before"]["offers"] == 2515
    assert expected["after"]["offers"] == 2513
    original = rows(conn)
    with pytest.raises(SnapshotError, match="stale"), conn.begin_nested():
        conn.execute(text("UPDATE content_availability SET display_priority=99 WHERE source_name='synthetic-1'"))
        repair._execute_review(conn, digest(expected))
    assert rows(conn) == original
    with conn.begin_nested() as probe:
        assert repair._execute_review(conn, digest(expected)) == expected
        assert repair._state(conn) == expected["after"]
        assert rows(conn)["content_availability_fetch_state"] == original["content_availability_fetch_state"]
        with pytest.raises(SnapshotError, match="changed"):
            repair._execute_review(conn, digest(expected))
        probe.rollback()
    assert rows(conn) == original
