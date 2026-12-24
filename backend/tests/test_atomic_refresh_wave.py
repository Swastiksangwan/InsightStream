"""Protected PostgreSQL commits with synthetic offline receipts and simulated backup files."""
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import psycopg2
import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

import test_refresh_batch_review as fixtures
from analytics.scripts.refresh import apply_refresh_wave as wave
from analytics.scripts.refresh import refresh_batch_review as batch
from analytics.scripts.refresh import refresh_batch_plan as plans
from analytics.scripts.refresh import replay_content_refresh as replay
from analytics.scripts.refresh.isolated_evidence import Refused
from scripts import database_snapshot as snapshots, migration_management as migrations


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("external transport forbidden")
    monkeypatch.delenv(batch.tm.TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr(batch.tm.requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(batch.tm, "fetch_or_reuse_json", forbidden)
    monkeypatch.setattr(plans, "historical_scope", lambda _: ["en", "null"])


def fake(url, **kwargs):
    response = fixtures.response(url, **kwargs)
    body = json.loads(response.content)
    i = body["id"] - 8000000
    base = body["videos"]["results"][0]
    body["videos"]["results"] = [] if i % 5 == 0 else [
        dict(base, key=f"TRAIL{n:06}", official=n == 0, type="Trailer" if not n else "Clip")
        for n in range(18)]
    response.content = batch.encode(body)
    return response


def seed(conn, count, mixed):
    ids = []
    for i in range(1, count + 1):
        data = fixtures.row(i)
        cid = conn.scalar(text("""INSERT INTO content
            (tmdb_id,title,content_type,original_language,release_date,overview,status,latest_activity_date)
            VALUES (:tmdb,:title,'series',:lang,'2020-01-01','preserve','Ongoing','2020-01-08')
            RETURNING id"""), dict(tmdb=int(data["source_id"]), title=data["title"], lang=data["original_language"]))
        ids.append(cid)
        if i % 2 == 0:
            conn.execute(text("UPDATE content SET status=NULL,latest_activity_date=NULL WHERE id=:id"), {"id": cid})
        conn.execute(text("INSERT INTO external_ids(content_id,source_name,external_id) VALUES (:id,'tmdb',:tid)"),
                     dict(id=cid, tid=data["source_id"]))
        conn.execute(text("""INSERT INTO content_series_metadata(content_id,series_status_normalized,last_refreshed_at)
                             VALUES (:id,'ongoing','2020-01-01')"""), dict(id=cid))
        if i % 2:
            payload = fake("/tv/" + data["source_id"], allow_redirects=False, params={"append_to_response": "videos"})
            details = json.loads(payload.content)
            metadata = batch.tm.build_series_metadata(details, [], fixtures.NOW.date())
            replay.metadata.update_series_metadata(conn, cid, {k: metadata[k] for k in replay.metadata.SERIES_METADATA_FIELDS})
        if not mixed:
            conn.execute(text("""INSERT INTO content_series_fetch_state
                (content_id,last_attempted_at,last_successful_at,last_applied_at,last_changed_at,change_source_at,
                 last_status,last_error,failure_class,retryable,consecutive_failure_count)
                VALUES (:id,'2023-01-01','2022-01-01','2022-01-01','2021-01-01','2021-01-01',
                        'failed','synthetic','network_transient',true,1)"""), dict(id=cid))
        elif i <= 2:
            conn.execute(text("""INSERT INTO content_series_fetch_state
                (content_id,last_attempted_at,last_source_fetched_at,last_successful_at,last_applied_at,
                 last_source_origin,last_request_signature,last_status)
                VALUES (:id,'2022-01-01','2022-01-01','2022-01-01','2022-01-01','fetched',repeat('a',64),'success')
                """), dict(id=cid))
        elif i == 4:
            conn.execute(text("""UPDATE content_series_metadata SET next_episode_air_date='2020-02-01'
                                 WHERE content_id=:id"""), dict(id=cid))
        conn.execute(text("""INSERT INTO content_video_fetch_state
            (content_id,source,last_attempted_at,last_fetched_at,last_fetch_status)
            VALUES (:id,'tmdb','2022-01-01','2022-01-01','success')"""), dict(id=cid))
        conn.execute(text("""INSERT INTO content_videos
            (content_id,site,source_video_id,video_type,name,official,language_code,country_code,published_at,size)
            SELECT :id,'YouTube','TRAIL'||lpad(n::text,6,'0'),CASE WHEN n=0 THEN 'Trailer' ELSE 'Clip' END,
                   CASE WHEN :changed AND n=1 THEN 'Old' ELSE 'Official Trailer' END,
                   n=0,:lang,'IN','2020-01-01T00:00:00Z',1080 FROM generate_series(0,:last) n"""),
                     dict(id=cid, changed=i % 2 == 0, lang=data["original_language"], last=16+i % 3))
        if i % 4 != 0:
            conn.execute(text("""INSERT INTO content_primary_videos(content_id,content_video_id)
                SELECT content_id,id FROM content_videos WHERE content_id=:id AND source_video_id=:key"""),
                         dict(id=cid, key="TRAIL000001" if i % 2 == 0 else "TRAIL000000"))
    # Match the catalog and video table sizes for full fingerprinting and planner scans.
    conn.execute(text("""WITH extra AS (
        INSERT INTO content (tmdb_id,title,content_type,original_language,release_date)
        SELECT n,'Background '||n,'movie','en','2020-01-01'
        FROM generate_series(9000001,9000000+(200-(SELECT count(*) FROM content))::int) n
        RETURNING id,tmdb_id)
        INSERT INTO external_ids(content_id,source_name,external_id) SELECT id,'tmdb',tmdb_id::text FROM extra"""))
    if mixed:
        conn.execute(text("""INSERT INTO content_video_fetch_state
            (content_id,source,last_attempted_at,last_fetched_at,last_fetch_status)
            SELECT id,'tmdb','2022-01-01','2022-01-01','success' FROM content WHERE tmdb_id=9000001"""))
        conn.execute(text("""INSERT INTO content_videos(content_id,site,source,source_video_id)
                             VALUES (:id,'YouTube','fixture','OTHER000002')"""), dict(id=ids[2]))
        conn.execute(text("""INSERT INTO content_video_fetch_state(content_id,source,last_fetch_status)
                             VALUES (:id,'fixture','success')"""), dict(id=ids[2]))
    conn.execute(text("""WITH background AS (
        SELECT array_agg(id ORDER BY id) AS ids FROM content WHERE tmdb_id > 9000000)
        INSERT INTO content_videos(content_id,site,source_video_id,video_type,language_code)
        SELECT ids[1+n%cardinality(ids)],'YouTube','BACKG'||lpad(n::text,6,'0'),'Trailer','en'
        FROM background,generate_series(1,(3507-(SELECT count(*) FROM content_videos))::int) n"""))
    return ids


def state(engine):
    raw = engine.raw_connection()
    try:
        return snapshots.snapshot(raw.driver_connection)
    finally:
        raw.rollback()
        raw.driver_connection.set_session(readonly=False, isolation_level="READ COMMITTED")
        raw.close()


def simulated_manifest(tmp_path, before):
    # No pg_dump, pg_restore or database creation. All hashes come from protected fixtures.
    archive = tmp_path / "synthetic.txt"
    archive.write_bytes(b"synthetic bytes only")
    verified = "insightstream_verify_20260101_120000_abc123"
    restored = dict(before, database=verified)
    proof = dict(verified=True, verification_database=verified, comparisons=snapshots.compare_snapshots(before, restored))
    batch.write(tmp_path, verified + ".json", dict(proof, restored_snapshot=restored))
    batch.write(tmp_path, "manifest.json", dict(proof, source_snapshot=before, source_database=before["database"],
                created_at_utc=batch.now(), backup_path=str(archive), sha256=migrations.sha256(archive),
                archive_readable=True, server_version=before["version"], backup_bytes=archive.stat().st_size,
                pg_dump_version="simulated", pg_restore_version="simulated",
                schema_verification_note="synthetic schema", limitations=["no archive or real restore"]))
    path = tmp_path / "manifest.json"
    path.chmod(0o600)
    return path


@pytest.fixture
def setup_wave(db_session, tmp_path):
    def create(count, mixed=False):
        engine = db_session.get_bind()
        name = engine.url.database
        assert name != replay.DEVELOPMENT
        root, out = tmp_path / "captures", tmp_path / "review"
        batch.fresh(root)
        with engine.begin() as conn:
            ids = seed(conn, count, mixed)
        with engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))
            conn.execute(text("SET LOCAL timezone='Asia/Kolkata'"))
            rows = plans.catalog(conn)
            hold = [r["content_id"] for r in rows if r["content_id"] not in ids
                    and not (mixed and r["source_id"] == "9000001")]
            plan = plans.make_plan(rows, fixtures.NOW, hold, plans.historical_scope, database=name)
            if mixed:
                assert plan["logical_requests"] == {"combined": 32, "videos": 1}
                assert plan["waves"]["videos"][0]["targets"][0]["item"]["tmdb_id"] == "9000001"
            pin = batch.digest(plan)
            plans.validate_plan(conn, plan, pin, "combined")
            batch.write(root, "plan.json", plan)
            assert fixtures.collect(root, plan, fake) == count
            index = batch.review(conn, root, plan, "combined", pin, out)
            conn.rollback()
        assert index["synthetic"] and index["ready_for_approval"] == (count <= 32)
        before = state(engine)
        args = SimpleNamespace(database=name, confirm_database=name, root=root, review=out,
                               plan_sha256=pin, approval_sha256=batch.digest(index), apply=True,
                               backup_manifest=simulated_manifest(tmp_path, before))
        return engine, args, ids, before
    return create


def verify_after(engine, args):
    read = engine.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
    return wave.transaction(read, SimpleNamespace(**{**vars(args), "apply": False}))


def series_history(engine, ids):
    with engine.connect().execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True) as conn:
        rows = conn.execute(text("""SELECT s.*, m.next_episode_air_date FROM content_series_fetch_state s
                                  JOIN content_series_metadata m USING(content_id)
                                  WHERE s.content_id=ANY(:ids)"""), dict(ids=ids))
        return {r.content_id: dict(r._mapping) for r in rows}


def check_first_collections(engine, ids, index, prior, result):
    current = series_history(engine, ids)
    assert set(prior) == set(ids[:2]) and set(current) == set(ids)
    assert all(r["last_status"] == "success" for r in prior.values())
    stamp = datetime.fromisoformat(result["applied_at"])
    changed = set()
    for group in index["groups"]:
        for entry in group["targets"]:
            cid, target = entry["content_id"], entry["differences"]
            row = current[cid]
            collected = datetime.fromisoformat(target["collected"])
            assert row["last_status"] == "success"
            assert row["last_successful_at"] == row["last_source_fetched_at"] == collected
            assert row["last_attempted_at"] == datetime.fromisoformat(target["attempted"])
            assert row["last_applied_at"] == stamp
            series = target["series_metadata"]
            if cid in prior:
                assert prior[cid]["last_successful_at"] < collected
            else:
                assert not series["state"]
                if any(series["changes"].values()):
                    changed.add(cid)
                    assert row["last_changed_at"] == stamp and row["change_source_at"] == collected
                else:
                    assert row["last_changed_at"] is row["change_source_at"] is None
            if cid == ids[3]:
                assert "next_episode_air_date" in series["clearings"] and row["next_episode_air_date"] is None
            if cid == ids[2]:
                assert target["videos"]["primary_before"] and target["videos"]["primary_action"] == "unchanged"
    assert 0 < len(changed) < 30
    return dict(inserted=len(current.keys()-prior.keys()), updated=len(prior), first_changed=len(changed),
                first_state_only=30-len(changed), prior_sha256=snapshots.digest(prior),
                final_sha256=snapshots.digest(current))


@pytest.mark.parametrize("count,mixed", [(5, False), (32, False), (32, True)])
@pytest.mark.parametrize("sample", [1, 2, 3])
def test_atomic_commit(setup_wave, count, mixed, sample, monkeypatch):
    engine, args, ids, before = setup_wave(count, mixed)
    prior = series_history(engine, ids) if mixed else None
    calls = []
    gate = migrations.verified_backup_snapshot

    def check(*a):
        calls.append("gate")
        return gate(*a)

    monkeypatch.setattr(migrations, "verified_backup_snapshot", check)
    statements = []

    class CountingCursor(psycopg2.extensions.cursor):
        def execute(self, query, vars=None):
            statements.append(1)
            return super().execute(query, vars)

    measured = create_engine(engine.url, connect_args={"cursor_factory": CountingCursor})
    try:
        with measured.connect():
            pass
        statements.clear()
        event.listen(measured, "commit", lambda c: calls.append("commit"))
        event.listen(measured, "rollback", lambda c: calls.append("rollback"))
        result = wave.transaction(measured, args)
        assert calls == ["gate", "commit"]
    finally:
        measured.dispose()
    assert result["titles"] == count and result["pending"] == 0
    assert before["tables"]["content_videos"]["rows"] == 3507
    post = verify_after(engine, args)
    assert post["status"] == "verified" and post["pending"] == 0 and post["applied_at"] == result["applied_at"]
    assert post["preservation_sha256"] == result["preservation_sha256"]
    after = state(engine)
    assert before["migration_management"] == after["migration_management"]
    assert before["schema_raw_sha256"] == after["schema_raw_sha256"]
    assert [k for k, v in before["sequences"].items() if v != after["sequences"][k]] == ["content_videos_id_seq"]
    changed = {k for k, v in before["tables"].items() if after["tables"][k] != v}
    assert changed == {"content", "content_series_fetch_state", "content_series_metadata", "content_videos",
                       "content_primary_videos", "content_video_fetch_state"}
    index = wave.read(args.review, "index.json")
    flags = {flag for g in index["groups"] for e in g["targets"] for flag in e["flags"]}
    assert {"primary replace", "primary remove", "primary create", "new empty snapshot",
            "video deletion", "video state only", "series state only"} <= flags
    assert len(index["groups"]) == (count + 4)//5
    assert all(e["application_eligible"] for g in index["groups"] for e in g["targets"])
    history = check_first_collections(engine, ids, index, prior, result) if mixed else None
    print("ATOMIC", json.dumps(dict(result, queries=len(statements), sample=sample, events=calls,
                                    mixed=mixed, history=history, post=post, domains=count*2,
                                    approval=args.approval_sha256, fixture_rows={
        k: before["tables"][k]["rows"] for k in ("content", "content_series_metadata", "content_videos")})))
    with pytest.raises(Refused, match="changed since backup"):
        wave.transaction(engine, args)
    if mixed:
        args.backup_manifest = simulated_manifest_in_new_directory(args, after)
        with pytest.raises(Refused, match="database changed"):
            wave.transaction(engine, args)
    assert state(engine) == after


OUTSIDE = {
    "background": "UPDATE content SET overview='unexpected' WHERE id=:other",
    "unrelated": "UPDATE external_ids SET source_url='unexpected' WHERE content_id=:other AND source_name='tmdb'",
    "background_video": "DELETE FROM content_videos WHERE id=(SELECT min(id) FROM content_videos WHERE content_id=:other)",
    "other_provider": """INSERT INTO content_videos(content_id,site,source,source_video_id)
                         VALUES (:selected,'YouTube','fixture','OTHER000001')""",
    "other_state": """INSERT INTO content_video_fetch_state(content_id,source,last_fetch_status)
                      VALUES (:selected,'fixture','success')""",
}


@pytest.mark.parametrize("stage", ["after_three_groups", "interrupt", "last_readback", "unexpected_field", "mixed_late", *OUTSIDE])
def test_whole_wave_rollback(setup_wave, monkeypatch, stage):
    mixed = stage == "mixed_late"
    engine, args, ids, before = setup_wave(32, mixed)
    prior = series_history(engine, ids) if mixed else None
    completed = []
    update = replay.videos.update_fetch_state
    events = []

    def committed(conn):
        events.append("commit")

    def rolled_back(conn):
        events.append("rollback")

    def injected(conn, cid, *values):
        result = update(conn, cid, *values)
        completed.append(cid)
        if len(completed) == 15:
            if stage == "after_three_groups":
                raise RuntimeError("injected after group three")
            if stage == "interrupt":
                raise KeyboardInterrupt()
        if len(completed) == 32 and stage == "unexpected_field":
            conn.execute(text("UPDATE content SET overview='unexpected' WHERE id=:id"), {"id": ids[0]})
        if len(completed) == 32 and stage in OUTSIDE:
            other = conn.execute(text("SELECT id FROM content WHERE tmdb_id=9000001 AND title='Background 9000001'")).scalar_one()
            assert other not in ids
            assert conn.execute(text(OUTSIDE[stage]), {"other": other, "selected": ids[0]}).rowcount == 1
            print("FAULT", stage, "exactly one unauthorized row")
        return result

    check = wave.verify_fields
    verified = []

    def late(before, after, stamp):
        check(before, after, stamp)
        verified.append(len(before["targets"]))
        if stage in ("last_readback", "mixed_late") and len(verified) == 7:
            raise RuntimeError("injected final readback failure")

    monkeypatch.setattr(replay.videos, "update_fetch_state", injected)
    monkeypatch.setattr(wave, "verify_fields", late)
    expected = {"interrupt": KeyboardInterrupt, "unexpected_field": Refused}.get(stage, RuntimeError)
    event.listen(engine, "commit", committed)
    event.listen(engine, "rollback", rolled_back)
    try:
        with pytest.raises(Refused if stage in OUTSIDE else expected,
                           match="outside approved rows" if stage in OUTSIDE else None):
            wave.transaction(engine, args)
    finally:
        event.remove(engine, "commit", committed)
        event.remove(engine, "rollback", rolled_back)
        observed = state(engine)
        print("BOUNDARY", stage, events, "changed tables", sorted(k for k in before["tables"]
              if before["tables"][k] != observed["tables"][k]))
    assert events == ["rollback"]
    assert completed == ids[:15 if stage in ("after_three_groups", "interrupt") else 32]
    if mixed:
        assert set(prior) == set(ids[:2]) and prior == series_history(engine, ids)
    if stage in OUTSIDE or stage in ("last_readback", "mixed_late"):
        assert sum(verified) == 32
    after = observed
    for key in ("tables", "catalog", "schema_sha256", "schema_raw_sha256", "migration_management"):
        assert after[key] == before[key]
    gaps = [name for name, val in before["sequences"].items() if after["sequences"][name] != val]
    assert gaps == ["content_videos_id_seq"]
    print("ROLLBACK", json.dumps(dict(stage=stage, written_titles=len(completed), groups_verified=len(verified),
                                      tables_matched=len(after["tables"]), sequence_gaps=gaps, events=events,
                                      series_rows=after["tables"]["content_series_fetch_state"],
                                      video_sequence=[s["sequences"][gaps[0]] for s in (before, after)],
                                      before=batch.digest(before["tables"]), after=batch.digest(after["tables"]))))


@pytest.mark.parametrize("fault", ["missing", "expired", "wrong_target", "unverified", "archive", "restore",
                                    "ledger", "database_changed", "no_confirmation"])
def test_backup_gate(setup_wave, fault):
    engine, args, ids, before = setup_wave(2)
    path = args.backup_manifest
    manifest = json.loads(path.read_bytes())
    if fault == "missing":
        args.backup_manifest = None
    elif fault == "expired":
        manifest["created_at_utc"] = (batch.ev.timestamp(batch.now()) - timedelta(hours=25)).isoformat()
    elif fault == "wrong_target":
        manifest["source_database"] = "other"
    elif fault == "unverified":
        manifest["verified"] = False
    elif fault == "archive":
        manifest["sha256"] = "0"*64
    elif fault == "restore":
        record = path.parent / (manifest["verification_database"] + ".json")
        data = json.loads(record.read_bytes())
        data["verified"] = False
        record.write_bytes(batch.encode(data))
    elif fault == "ledger":
        manifest["source_snapshot"]["migration_management"]["history_sha256"] = "0"*64
    elif fault == "database_changed":
        with engine.begin() as c:
            c.execute(text("UPDATE content SET overview='changed' WHERE id=:id"), {"id": ids[0]})
        before = state(engine)
    else:
        args.confirm_database = None
    path.write_bytes(batch.encode(manifest))
    with pytest.raises((Refused, migrations.MigrationError)):
        wave.transaction(engine, args)
    assert before == state(engine)


@pytest.mark.parametrize("fault", ["edited", "obsolete", "missing", "extra", "order", "duplicate", "blocked",
                                    "mixed", "receipt", "journal", "plan", "code", "summary", "drift",
                                    "changed_eligibility", "calendar", "old_source"])
def test_reject_bad_review_before_writes(setup_wave, monkeypatch, fault):
    engine, args, ids, before = setup_wave(6)
    index = wave.read(args.review, "index.json")
    groups = index["groups"]
    group = groups[0]
    entries = group["targets"]
    if fault == "edited":
        entries[0]["changes"] = {"edited": True}
    elif fault == "obsolete":
        args.approval_sha256 = "a"*64
    elif fault == "missing":
        groups.pop()
    elif fault == "extra":
        groups.append(group)
    elif fault == "order":
        groups.reverse()
    elif fault == "duplicate":
        entries[0] = entries[1]
    elif fault == "blocked":
        entries[0].update(status="waiting", application_eligible=False)
    elif fault == "mixed":
        entries[0]["item"]["refresh_scopes"] = ["videos"]
    elif fault == "receipt":
        path = next((args.review / "combined-002").glob("*/*.meta.json"))
        path.write_bytes(b"{}")
    elif fault == "journal":
        (args.root / "combined" / str(ids[-1]) / "request.json").write_bytes(b"{}")
    elif fault == "plan":
        plan = wave.read(args.root, "plan.json")
        plan["waves"]["combined"][0]["targets"].reverse()
        (args.root / "plan.json").write_bytes(batch.encode(plan))
        args.plan_sha256 = batch.digest(plan)
    elif fault == "code":
        monkeypatch.setattr(plans, "implementation", lambda: {})
    elif fault == "summary":
        (args.review / "summary.md").write_bytes(b"edited")
    elif fault == "drift":
        with engine.begin() as conn:
            conn.execute(text("UPDATE content SET overview='other' WHERE id=:id"), {"id": ids[-1]})
        before = state(engine)
        args.backup_manifest = simulated_manifest_in_new_directory(args, before)
    elif fault == "changed_eligibility":
        original = plans.planner.build_refresh_plan

        def stale(rows, instant):
            values = original(rows, instant)
            return values if instant == fixtures.NOW else [v for v in values if v["content_id"] != ids[-1]]
        monkeypatch.setattr(plans.planner, "build_refresh_plan", stale)
    elif fault == "calendar":
        original = replay.lifecycle

        def drift(source, core, prior, day):
            value = original(source, core, prior, day)
            if source.item["content_id"] == ids[-1]:
                value["core"]["status"] = "different decision"
            return value
        monkeypatch.setattr(replay, "lifecycle", drift)
    elif fault == "old_source":
        with engine.begin() as conn:
            conn.execute(text("""UPDATE content_video_fetch_state SET last_fetched_at=now()+interval '1 day'
                                 WHERE content_id=:id"""), {"id": ids[-1]})
        before = state(engine)
        args.backup_manifest = simulated_manifest_in_new_directory(args, before)
    (args.review / "index.json").write_bytes(batch.encode(index))
    if fault in ("missing", "extra", "order", "duplicate", "blocked", "mixed"):
        args.approval_sha256 = batch.digest(index)
        (args.review / "summary.md").write_bytes(batch.summary(index))
    monkeypatch.setattr(replay.series, "record_success", lambda *a, **kw: pytest.fail("premature write"))
    with pytest.raises(Refused):
        wave.transaction(engine, args)
    assert before == state(engine)


def simulated_manifest_in_new_directory(args, before):
    folder = args.root.parent / "new-evidence"
    batch.fresh(folder)
    return simulated_manifest(folder, before)


def test_lock_and_reapply(setup_wave):
    engine, args, ids, before = setup_wave(5)
    with engine.begin() as other:
        other.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": migrations.MIGRATION_LOCK_KEY})
        with pytest.raises(Refused, match="lock busy"):
            wave.transaction(engine, args)
    assert before == state(engine)
    committed = wave.transaction(engine, args)
    after = state(engine)
    args.backup_manifest = simulated_manifest_in_new_directory(args, after)
    with pytest.raises(Refused, match="database changed"):
        wave.transaction(engine, args)
    assert after == state(engine)
    # Current target convergence alone cannot establish the pre-write boundary.
    with engine.begin() as conn:
        assert conn.execute(text("UPDATE content SET overview='later change' WHERE tmdb_id=9000001")).rowcount == 1
    assert verify_after(engine, args)["preservation_sha256"] != committed["preservation_sha256"]
    with engine.begin() as conn:
        conn.execute(text("UPDATE content SET overview='later change' WHERE id=:id"), {"id": ids[-1]})
    with pytest.raises(Refused, match="field mismatch"):
        verify_after(engine, args)


def test_oversize(setup_wave):
    engine, args, ids, before = setup_wave(33)
    with pytest.raises(Refused, match="wave size"):
        wave.transaction(engine, args)
    assert state(engine) == before


def test_competing_table_writer(setup_wave):
    engine, args, ids, before = setup_wave(2)
    with engine.begin() as other:
        other.execute(text("LOCK TABLE public.content IN ROW EXCLUSIVE MODE"))
        with pytest.raises((psycopg2.errors.LockNotAvailable, OperationalError)) as exc:
            wave.transaction(engine, args)
        assert getattr(exc.value, "orig", exc.value).pgcode == "55P03"
    assert before == state(engine)


def test_old_capture_and_calendar_guards(setup_wave, monkeypatch):
    engine, args, ids, before = setup_wave(2)
    plan = wave.read(args.root, "plan.json")
    group, sources, _ = wave.checked_review(args, plan)[0]
    with engine.connect() as conn:
        conn.execute(text("UPDATE content_video_fetch_state SET last_fetched_at=now()+interval '1 day' "
                          "WHERE content_id=:id"), {"id": ids[0]})
        with pytest.raises(Refused, match="older source"):
            replay.prepare_sources(conn, group, sources)
        conn.rollback()
    original = replay.lifecycle

    def drift(source, core, old, day):
        result = original(source, core, old, day)
        if source.item["content_id"] == ids[0] and day > source.collected.astimezone(replay.CALENDAR).date():
            result["core"]["status"] = "changed day"
        return result

    monkeypatch.setattr(replay, "lifecycle", drift)
    with engine.connect() as conn:
        report, _ = replay.prepare_sources(conn, group, sources, as_of=sources[0].collected.date()+timedelta(days=2))
    assert "calendar_drift" in batch.describe(report["review"]["targets"][0])["flags"]
    assert state(engine) == before
