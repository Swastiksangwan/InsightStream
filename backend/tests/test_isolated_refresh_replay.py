"""Synthetic captures only. All SQL uses the protected fixture connection."""

from argparse import Namespace
from datetime import timedelta
from hashlib import sha256
import json

import pytest
from sqlalchemy import text

from analytics.scripts.refresh import isolated_evidence as ev
from analytics.scripts.refresh import replay_content_refresh as replay
from analytics.scripts.refresh import run_content_refresh as ordinary


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv(ev.tm.TOKEN_ENV_VAR, raising=False)

    def forbidden(*args, **kwargs):
        pytest.fail("replay attempted collection")

    monkeypatch.setattr(ev.tm.requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(ev.tm, "fetch_or_reuse_json", forbidden)


def seal(args):
    path = args.source / args.manifest
    path.write_text("".join(f"{sha256(p.read_bytes()).hexdigest()}  {p.relative_to(args.source)}\n"
                            for p in sorted(args.source.rglob("*")) if p.is_file() and p != path))
    args.manifest_sha256 = sha256(path.read_bytes()).hexdigest()


FIRST = "2021-10-01T08:00:00.654321+00:00"
SECOND = "2022-01-01T08:00:00.987654+00:00"


def bundle(tmp_path, ids=(101, 102), *, when=FIRST, empty=False, mutate=None):
    collected = ev.timestamp(when)
    started = (collected - timedelta(seconds=2, microseconds=123456)).isoformat()
    finished = (collected - timedelta(microseconds=4321)).isoformat()
    root = tmp_path / "isolated"
    root.mkdir(mode=0o700, parents=True)
    args = Namespace(source=root, manifest="checksums", target=[], database="insightstream_test",
                     output=tmp_path / "results.json", apply=True, confirm_database="insightstream_test",
                     review=tmp_path / "results.json", backup_manifest=None, approval_sha256=None)
    targets = []
    for n, cid in enumerate(ids):
        tv = n == 0
        tid = 9100000 + n
        title = f"Fictional replay {n}"
        scopes = ["series_metadata", "videos"] if tv else ["videos"]
        args.target.append(f"{cid}:" + ",".join(scopes))
        item = dict(content_id=cid, tmdb_id=str(tid), title=title, content_type="series" if tv else "movie",
                    original_language="en", refresh_scopes=scopes)
        path = f"/tv/{tid}" if tv else f"/movie/{tid}"
        params = dict(language="en-US", append_to_response="videos", include_video_language="en,null")
        data = dict(id=tid, original_language="en", videos={"results": []})
        if tv:
            data.update(name=title, first_air_date="2020-01-01", last_air_date="2020-01-08",
                        status="Returning Series", number_of_seasons=1, number_of_episodes=10,
                        type="Scripted", in_production=True,
                        seasons=[dict(season_number=1, air_date="2020-01-01", episode_count=10)],
                        last_episode_to_air=dict(season_number=1, episode_number=2, air_date="2020-01-08"),
                        next_episode_to_air=None)
        else:
            data.update(title=title, release_date="2020-01-01")
        if not empty:
            data["videos"]["results"].append(dict(site="YouTube", key="aaaaaaa0001", type="Trailer",
                                                  name="Trailer", size=1080, official=True, iso_639_1="en",
                                                  iso_3166_1="US", published_at="2020-01-01T00:00:00Z"))
        if mutate:
            mutate(data)
        raw, cache = json.dumps(data).encode(), json.dumps(data, indent=2).encode()
        sig = ev.tm.build_request_signature(path, params)
        receipt = dict(request_signature=sig, source="tmdb", request_path=path, request_parameters=params,
                       response_status=200, response_sha256=sha256(cache).hexdigest(), fetched_at=when)
        request = dict(content_id=cid, path=path, params=params, outcome="fetched", receipt=receipt,
                       attempts=[dict(signature=sig, time=started, end=finished, status=200,
                                      original_sha256=sha256(raw).hexdigest())])
        folder = root / f"capture-{n}"
        folder.mkdir()
        files = {}
        for key, buf in dict(body=raw, cache=cache, request=json.dumps(request).encode(),
                             receipt=json.dumps(receipt).encode()).items():
            name = folder / f"sample-{key}.json"
            name.write_bytes(buf)
            files[key] = str(name.relative_to(root))
        targets.append(dict(item=item, path=path, params=params, prior_languages=["en", "null"], files=files))
    (root / "plan.json").write_text(json.dumps({"targets": targets}))
    seal(args)
    return args


def test_ordinary_defaults_and_offline(tmp_path):
    args = ordinary.parse_args(["--dry-run"])
    assert not args.offline and not args.refresh
    assert ordinary.parse_args(["--dry-run", "--offline"]).offline
    assert len(ev.load(bundle(tmp_path))) == 2


@pytest.mark.parametrize("targets", [[], ["1:videos"] * 2, ["1:videos,videos"], ["1:all"],
                                     ["0:videos"], ["101:videos"], [f"{n}:videos" for n in range(1, 7)]])
def test_exact_batch(tmp_path, targets):
    args = bundle(tmp_path)
    args.target = targets
    with pytest.raises(ev.Refused):
        ev.load(args)


@pytest.mark.parametrize("fault", ["signature", "status", "language", "path", "id", "naive", "future",
                                   "duplicate", "symlink", "escape", "body", "cache", "different", "scope"])
def test_bad_capture(tmp_path, fault):
    args = bundle(tmp_path)
    folder = args.source / "capture-0"
    request = folder / "sample-request.json"
    r = json.loads(request.read_bytes())
    receipt = r["receipt"]
    body = folder / "sample-body.json"
    plan = args.source / "plan.json"
    batch = json.loads(plan.read_bytes())
    target = batch["targets"][0]
    if fault == "signature":
        receipt["request_signature"] = r["attempts"][0]["signature"] = "0" * 64
    elif fault == "status":
        receipt["response_status"] = 429
    elif fault == "language":
        receipt["request_parameters"]["include_video_language"] = "en"
    elif fault == "path":
        receipt["request_path"] = "/movie/9100000"
    elif fault == "id":
        target["item"]["tmdb_id"] = "4444"
    elif fault == "naive":
        receipt["fetched_at"] = "2021-10-01T08:00:00"
    elif fault == "future":
        receipt["fetched_at"] = "2999-10-01T08:00:00Z"
    elif fault == "duplicate":
        batch["targets"].append(target)
    elif fault == "symlink":
        other = body.rename(tmp_path / "external")
        body.symlink_to(other)
    elif fault == "escape":
        target["files"]["body"] = "../other"
    elif fault == "body":
        body.write_bytes(body.read_bytes() + b" ")
    elif fault == "cache":
        (folder / "sample-cache.json").write_bytes(b"{}")
    elif fault == "different":
        body.write_bytes(b"{}")
        r["attempts"][0]["original_sha256"] = sha256(body.read_bytes()).hexdigest()
    elif fault == "scope":
        target["prior_languages"].append("fr")
    request.write_text(json.dumps(r))
    (folder / "sample-receipt.json").write_text(json.dumps(receipt))
    plan.write_text(json.dumps(batch))
    seal(args)
    with pytest.raises((ev.Refused, OSError)):
        ev.load(args)


@pytest.fixture
def mixed(db_session, tmp_path):
    ids = []
    for n, kind in enumerate(("series", "movie")):
        tid = 9100000 + n
        cid = db_session.scalar(text("""INSERT INTO content
            (tmdb_id,title,content_type,original_language,release_date)
            VALUES (:tid,:title,:kind,'en','2020-01-01') RETURNING id"""),
                                dict(tid=tid, title=f"Fictional replay {n}", kind=kind))
        db_session.execute(text("""INSERT INTO external_ids (content_id,source_name,external_id)
                                 VALUES (:id,'tmdb',:tid)"""), dict(id=cid, tid=str(tid)))
        ids.append(cid)
    db_session.execute(text("""INSERT INTO content_series_metadata (content_id,last_refreshed_at)
                             VALUES (:id,'2020-01-01')"""), dict(id=ids[0]))
    db_session.commit()
    return ids, fixture_bundle(db_session, tmp_path, ids)


def fixture_bundle(session, path, ids, **kwargs):
    args = bundle(path, ids, **kwargs)
    args.database = args.confirm_database = session.get_bind().url.database
    return args


def approve(session, args):
    args.approval_sha256 = replay.preview(session.connection(), args)
    return json.loads(args.review.read_bytes())["review"]


def assert_times(target, when):
    collected = ev.timestamp(when)
    started = collected - timedelta(seconds=2, microseconds=123456)
    video = target["videos"]["state"]
    assert video["last_attempted_at"] == started
    assert video["last_fetched_at"] == collected
    state = target["series_metadata"]["state"]
    assert state["last_attempted_at"] == started
    assert state["last_successful_at"] == state["last_source_fetched_at"] == collected
    assert state["last_request_signature"] == target["signature"]
    assert state["last_source_origin"] == "reused"


def test_committed_convergence_and_state_only(mixed, db_session, tmp_path):
    ids, args = mixed
    with db_session.begin():
        first = approve(db_session, args)
        assert first["pending_domains"] == 3
        assert first["targets"][0]["videos"]["primary_action"] == "create"
        applied = db_session.scalar(text("SELECT transaction_timestamp()"))
        assert replay.apply_batch(db_session.connection(), args) == 3
    with db_session.begin():
        result, writes = replay.prepare(db_session.connection(), args)
        assert not writes
        assert_times(result["review"]["targets"][0], FIRST)
        series = result["review"]["targets"][0]["series_metadata"]
        assert series["prior"]["last_episode_air_date"].isoformat() == "2020-01-08"
        before = series["state"]["last_changed_at"]
        assert before == applied == series["state"]["last_applied_at"]
        assert series["state"]["change_source_at"] == ev.timestamp(FIRST)
        newer = fixture_bundle(db_session, tmp_path / "next", ids, when=SECOND)
        assert approve(db_session, newer)["pending_domains"] == 3
        reapplied = db_session.scalar(text("SELECT transaction_timestamp()"))
        assert replay.apply_batch(db_session.connection(), newer) == 3
    with db_session.begin():
        result, writes = replay.prepare(db_session.connection(), newer)
        assert not writes
        state = result["review"]["targets"][0]["series_metadata"]["state"]
        assert_times(result["review"]["targets"][0], SECOND)
        assert state["last_applied_at"] == reapplied
        assert state["last_changed_at"] == before and state["change_source_at"] == ev.timestamp(FIRST)
        with pytest.raises(ev.Refused, match="older"):
            replay.prepare(db_session.connection(), args)
        cleared = fixture_bundle(db_session, tmp_path / "empty", ids, empty=True, when="2023-01-01T00:00:00Z")
        video = approve(db_session, cleared)["targets"][0]["videos"]
        assert video["primary_action"] == "remove" and video["rows"][0]["action"] == "removed"
        assert replay.apply_batch(db_session.connection(), cleared) == 3
    with db_session.begin():
        result, writes = replay.prepare(db_session.connection(), cleared)
        assert not writes and result["review"]["targets"][0]["videos"]["primary_before"] is None


@pytest.mark.parametrize("history", ["absent", "failure_only"])
@pytest.mark.parametrize("capture", ["empty", "update", "replace"])
def test_unknown_video_order(mixed, db_session, tmp_path, history, capture):
    ids, _ = mixed
    cid = ids[-1]
    key = "aaaaaaa0001" if capture == "update" else "bbbbbbb0002"
    with db_session.begin():
        video_id = db_session.scalar(text("""INSERT INTO content_videos
            (content_id,site,source_video_id,video_type,name,official,language_code,created_at)
            VALUES (:id,'YouTube',:key,'Trailer','Newer',false,'en','2023-01-01') RETURNING id"""),
                                     dict(id=cid, key=key))
        db_session.execute(text("""INSERT INTO content_primary_videos (content_id,content_video_id)
                                 VALUES (:id,:video)"""), dict(id=cid, video=video_id))
        if history == "failure_only":
            replay.videos.update_fetch_state(db_session.connection(), cid, "failed", "timeout",
                                             ev.timestamp("2020-01-01T00:00:00Z"), None)
    older = fixture_bundle(db_session, tmp_path / "older", ids, empty=capture == "empty")
    with pytest.raises(ev.Refused, match="verified video collection"):
        replay.prepare(db_session.connection(), older)
    assert replay.videos.load_existing_state(db_session.connection(), cid)[1] == ("YouTube", key)
    assert not older.review.exists()


def test_verified_empty_to_first_primary_preserves_null_change_times(mixed, db_session, tmp_path):
    ids, _ = mixed
    empty = fixture_bundle(db_session, tmp_path / "empty", ids, empty=True)
    with db_session.begin():
        approve(db_session, empty)
        replay.apply_batch(db_session.connection(), empty)
        # Existing lifecycle data with no recorded change history and an intervening failed attempt.
        db_session.execute(text("""UPDATE content_series_fetch_state
            SET last_changed_at=NULL, change_source_at=NULL, last_status='failed',
                last_error='timeout', failure_class='timeout', retryable=true, consecutive_failure_count=1
            WHERE content_id=:id"""), {"id": ids[0]})
        replay.videos.update_fetch_state(db_session.connection(), ids[0], "failed", "timeout",
                                         ev.timestamp("2021-11-01T00:00:00Z"), None, retryable=True)
    newer = fixture_bundle(db_session, tmp_path / "populated", ids, when=SECOND)
    with db_session.begin():
        target = approve(db_session, newer)["targets"][0]
        assert target["videos"]["primary_action"] == "create"
        assert not target["series_metadata"]["bookkeeping"]["advance_last_change"]
        assert replay.apply_batch(db_session.connection(), newer) == 3
    with db_session.begin():
        result, writes = replay.prepare(db_session.connection(), newer)
        assert not writes
        target = result["review"]["targets"][0]
        assert_times(target, SECOND)
        state = target["series_metadata"]["state"]
        assert state["last_changed_at"] is None and state["change_source_at"] is None
        assert state["last_error"] is None and not state["retryable"]
        video = target["videos"]
        assert video["primary_before"] == ("YouTube", "aaaaaaa0001")
        assert video["state"]["last_fetch_error"] is None and not video["state"]["last_fetch_retryable"]


@pytest.mark.parametrize("fault", ["video_attempt", "series_attempt", "last_change", "change_source"])
def test_wrong_bookkeeping_rolls_back(mixed, db_session, tmp_path, monkeypatch, fault):
    ids, _ = mixed
    empty = fixture_bundle(db_session, tmp_path / "empty", ids, empty=True)
    with db_session.begin():
        approve(db_session, empty)
        replay.apply_batch(db_session.connection(), empty)
    newer = fixture_bundle(db_session, tmp_path / "populated", ids, when=SECOND)
    with db_session.begin():
        before = approve(db_session, newer)
        assert not before["targets"][0]["series_metadata"]["bookkeeping"]["advance_last_change"]
    original = replay.videos.update_fetch_state
    injected = []

    def corrupt(conn, cid, *args):
        success = original(conn, cid, *args)
        if cid == ids[-1]:
            assert replay.videos.load_existing_state(conn, ids[0])[1] == ("YouTube", "aaaaaaa0001")
            sql = {
                "video_attempt": "UPDATE content_video_fetch_state SET last_attempted_at=last_fetched_at",
                "series_attempt": "UPDATE content_series_fetch_state SET last_attempted_at=last_successful_at",
                "last_change": "UPDATE content_series_fetch_state SET last_changed_at=last_applied_at",
                "change_source": "UPDATE content_series_fetch_state SET change_source_at=last_successful_at",
            }[fault]
            assert conn.execute(text(sql + " WHERE content_id=:id"), {"id": ids[0]}).rowcount == 1
            injected.append(fault)
        return success

    monkeypatch.setattr(replay.videos, "update_fetch_state", corrupt)
    with pytest.raises(ev.Refused, match="bookkeeping"), db_session.begin():
        replay.apply_batch(db_session.connection(), newer)
    assert injected == [fault]
    with db_session.begin():
        after, _ = replay.prepare(db_session.connection(), newer)
        assert replay.canonical(after["review"]) == replay.canonical(before)


def test_mid_batch_rollback(mixed, db_session, monkeypatch):
    ids, args = mixed
    with db_session.begin():
        before = approve(db_session, args)

    def fail(conn, cid, plan):
        if cid == ids[-1]:
            assert conn.scalar(text("SELECT count(*) FROM content_videos WHERE content_id=:id"), {"id": ids[0]})
            raise RuntimeError("injected")
        original(conn, cid, plan)

    original = replay.videos.apply_video_snapshot
    monkeypatch.setattr(replay.videos, "apply_video_snapshot", fail)
    with pytest.raises(RuntimeError, match="injected"), db_session.begin():
        replay.apply_batch(db_session.connection(), args)
    after, _ = replay.prepare(db_session.connection(), args)
    assert replay.canonical(after["review"]) == replay.canonical(before)


@pytest.mark.parametrize("fault", ["confirmation", "approval", "data", "code", "identity", "newer", "equal"])
def test_stale_or_unsafe(mixed, db_session, monkeypatch, fault):
    ids, args = mixed
    with db_session.begin():
        approve(db_session, args)
        if fault == "confirmation":
            args.confirm_database = "other"
        elif fault == "approval":
            args.approval_sha256 = None
        elif fault == "data":
            db_session.execute(text("UPDATE content SET status='other' WHERE id=:id"), {"id": ids[0]})
        elif fault == "code":
            monkeypatch.setattr(replay, "implementation", lambda: {})
        elif fault == "identity":
            db_session.execute(text("UPDATE external_ids SET external_id='333' WHERE content_id=:id"),
                               {"id": ids[0]})
        else:
            db_session.execute(text("""INSERT INTO content_video_fetch_state
                (content_id,source,last_attempted_at,last_fetched_at,last_fetch_status,
                 consecutive_failure_count,last_failure_class)
                VALUES (:id,'tmdb','2022-01-01',:ts,:status,:failures,:reason)"""),
                               dict(id=ids[0], failures=int(fault == "newer"),
                                    reason="http" if fault == "newer" else None, ts=None if fault == "newer" else FIRST,
                                    status="failed" if fault == "newer" else "success"))
        with pytest.raises(ev.Refused):
            replay.apply_batch(db_session.connection(), args)
        assert not db_session.scalar(text("SELECT count(*) FROM content_videos WHERE content_id=:id"),
                                     {"id": ids[0]})


def test_development_gates_before_connection(tmp_path):
    args = bundle(tmp_path)
    args.output = None
    args.confirm_database = args.database = replay.DEVELOPMENT
    args.approval_sha256 = "0" * 64
    with pytest.raises(ev.Refused, match="gate"):
        replay.run(args)


def test_fresh_package_and_distinct_names(tmp_path):
    args = bundle(tmp_path)
    captures = []
    for target in json.loads((args.source / "plan.json").read_bytes())["targets"]:
        captures.append((target["item"], target["prior_languages"],
                         *((args.source / target["files"][k]).read_bytes()
                           for k in ("request", "body", "cache", "receipt"))))
    expected = ev.load(args)
    args.source = tmp_path / "sealed"
    args.manifest = "SHA256SUMS"
    args.manifest_sha256 = ev.package_captures(args.source, captures)
    assert ev.load(args) == expected
    with pytest.raises(FileExistsError):
        ev.package_captures(args.source, captures)
    with (args.source / "plan.json").open("ab") as f:
        f.write(b" ")
    with pytest.raises(ev.Refused, match="checksum"):
        ev.load(args)


@pytest.mark.parametrize("kind", ["season", "episode", "video", "language", "deleted", "media"])
def test_reject_partial_before_write(mixed, db_session, tmp_path, kind):
    def partial(data):
        if "name" not in data:
            return
        if kind == "season":
            data["seasons"].clear()
        elif kind == "episode":
            data["last_episode_to_air"] = {}
        elif kind == "video":
            data["videos"]["results"][0].pop("official")
        elif kind == "language":
            data["videos"]["results"][0]["iso_639_1"] = "fr"
        elif kind == "deleted":
            del data["videos"]
        else:
            data["media_type"] = "movie"

    args = fixture_bundle(db_session, tmp_path / "partial", mixed[0], mutate=partial)
    with pytest.raises((ev.Refused, KeyError)):
        replay.prepare(db_session.connection(), args)


def test_calendar_drift_is_visible_and_blocks(mixed, db_session, tmp_path):
    def later(data):
        if "name" in data:
            data["number_of_seasons"] = 2
            data["seasons"].append(dict(season_number=2, air_date="2022-01-01"))

    args = fixture_bundle(db_session, tmp_path / "changed", mixed[0], mutate=later)
    with db_session.begin():
        series = approve(db_session, args)["targets"][0]["series_metadata"]
        assert series["calendar_drift"]
        assert series["historical"]["series"]["released_seasons_count"] == 1
        assert series["changes"]["series"]["released_seasons_count"] == 2
        with pytest.raises(ev.Refused, match="calendar drift"):
            replay.apply_batch(db_session.connection(), args)


def test_preview_output_exclusive_and_separate(mixed, db_session):
    args = mixed[1]
    approve(db_session, args)
    with pytest.raises(FileExistsError):
        replay.preview(db_session.connection(), args)
    args.output = args.source / "unwanted.json"
    with pytest.raises(ev.Refused, match="outside"):
        replay.preview(db_session.connection(), args)
    assert not args.output.exists()
