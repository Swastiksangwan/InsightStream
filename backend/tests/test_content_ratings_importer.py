"""Synthetic receipts and real transactions on the protected fixture database."""
import json
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import text

from analytics.scripts.ingestion import import_content_ratings_from_preview as imp


ITEM = dict(content_id=1, title="Test", content_type="movie", year=2014, tmdb_id=157336,
            external_tmdb="157336", imdb_id="tt0816692")


def receipt(directory, item=ITEM, stamp="2026-07-11T05:30:00+05:30", **overrides):
    path, name = imp.identity(item)
    data = dict(id=item["tmdb_id"], vote_average=8.1, vote_count=1234)
    if item["content_type"] == "movie":
        data.update(title=item["title"], release_date=f"{item['year']}-01-01", imdb_id=item["imdb_id"])
    else:
        data.update(name=item["title"], first_air_date=f"{item['year']}-01-01")
    data.update(overrides)
    file = directory / name
    imp.tmdb.save_json(file, data)
    imp.tmdb.save_cache_metadata(file, path, {}, imp.tmdb.build_request_signature(path, {}), stamp)
    return file


def status(directory, item=ITEM):
    return imp.inspect_evidence(item, directory, {})


def test_rating_importer_calculates_normalized_score_when_missing():
    row, = imp.tmdb.build_tmdb_rating_preview({"vote_average": 8.4, "vote_count": 12000}, [])
    assert row["normalized_score"] == 84 and row["vote_count"] == 12000
    assert imp.valid_pair(10, 1)


@pytest.mark.parametrize("score,votes", [
    (12, 2), (-1, 1), (0, 0), (0, 3), (True, 1), (None, 10), (float("nan"), 3),
    (8, -1), (8, 0), (8, None), (8, 4.5), (8, True), (8, "123"), (8, 2147483648),
])
def test_invalid_pairs_are_rejected_instead_of_clamped(tmp_path, score, votes):
    receipt(tmp_path, vote_average=score, vote_count=votes)
    assert status(tmp_path) == "invalid_pair"
    assert not imp.tmdb.build_tmdb_rating_preview(dict(vote_average=score, vote_count=votes), [])


@pytest.mark.parametrize("bad", [
    dict(id=157337), dict(id=True), dict(media_type="tv"), dict(first_air_date="2014-01-01"),
    dict(title="Different work"), dict(external_ids={"imdb_id": "tt0000001"}),
    dict(imdb_id="tt0000001"), dict(release_date="2024-01-01"),
])
def test_identity_is_bound_to_movie_namespace(tmp_path, bad):
    receipt(tmp_path, **bad)
    assert status(tmp_path) == "identity_conflict"


@pytest.mark.parametrize("change,expected", [
    (dict(source="imdb"), "invalid_receipt"), (dict(request_path="/tv/157336"), "invalid_receipt"),
    (dict(response_status=429), "invalid_receipt"), (dict(request_signature="x"), "invalid_receipt"),
    (dict(fetched_at=None), "invalid_timestamp"), (dict(fetched_at="2026-01-01"), "invalid_timestamp"),
    (dict(fetched_at="2099-01-01T00:00:00Z"), "invalid_timestamp"),
    (dict(response_sha256="x"), "checksum_conflict"),
])
def test_invalid_receipts_cannot_be_imported(tmp_path, change, expected):
    sidecar = imp.tmdb.cache_metadata_path(receipt(tmp_path))
    meta = json.loads(sidecar.read_text())
    imp.tmdb.save_json(sidecar, {**meta, **change})
    assert status(tmp_path) == expected
    del meta["response_sha256"]
    imp.tmdb.save_json(sidecar, meta)
    assert status(tmp_path) == "unbound_legacy"


def test_collection_creates_verifiable_receipt_without_appending_other_domains(tmp_path, monkeypatch):
    calls = []

    def fetch(path, token, params, policy, **kwargs):
        calls.append((path, params, policy.max_retries))
        return dict(id=157336, title="Test", release_date="2014-01-01",
                    imdb_id=ITEM["imdb_id"], vote_average=8.35, vote_count=600)

    monkeypatch.setenv(imp.tmdb.TOKEN_ENV_VAR, "synthetic")
    monkeypatch.setattr(imp.tmdb, "fetch_tmdb_json", fetch)
    directory = tmp_path / "new"
    imp.collect([ITEM], directory)
    assert calls == [("/movie/157336", {"language": "en-US"}, 1)]
    assert status(directory) == "verified"


def test_duplicates_and_unguarded_apply_are_refused():
    with pytest.raises(ValueError):
        json.loads('{"id":1,"id":2}', object_pairs_hook=imp.unique_keys)
    assert imp.main(["--apply"]) == 1
    with pytest.raises(imp.RatingsImportError):
        imp.identity(dict(ITEM, external_tmdb="1"))


def test_local_collect_rejects_bulk_and_preserves_cache(tmp_path, monkeypatch):
    monkeypatch.setenv(imp.tmdb.TOKEN_ENV_VAR, "synthetic")
    with pytest.raises(imp.RatingsImportError):
        imp.collect([ITEM] * 6, tmp_path / "new")
    with pytest.raises(FileExistsError):
        imp.collect([ITEM], tmp_path)


@pytest.mark.parametrize("score,votes,action", [
    (8, 100, "freshness_only"), (8, 101, "votes_only"),
    (8.1, 100, "rating_only"), (8.1, 101, "rating_and_votes"),
])
def test_age_and_precision_rules(score, votes, action):
    row = dict(raw_score=Decimal(8), normalized_score=80, vote_count=100,
               raw_score_scale=10, fetched_at=datetime(2026, 7, 10), source_payload=None)
    ev = dict(status="verified", sha256="a", collected_at="2026-07-11T00:00:00+00:00",
              score=score, votes=votes)
    assert imp.classify(row, ev) == action
    assert imp.classify(dict(row, raw_score_scale=5), ev) == "stored_conflict"
    assert imp.classify(dict(row, fetched_at=datetime(2026, 7, 12)), ev) == "stale"
    assert imp.classify(dict(row, fetched_at=datetime(2026, 7, 11)), ev) == (
        "unchanged" if action == "freshness_only" else "timestamp_conflict")


def test_scoped_transaction_and_convergence(db_session, tmp_path, monkeypatch):
    conn = db_session.connection()
    items = [r for r in imp.catalog(conn, []) if r["title"] in ("Interstellar", "Breaking Bad", "Barbie")]
    ids = [item["content_id"] for item in items]
    assert len(items) == 3
    with pytest.raises(imp.RatingsImportError):
        imp.catalog(conn, ids + ids)
    for item in items:
        receipt(tmp_path, item)

    def protected():
        return conn.execute(text("""SELECT to_jsonb(r)::text FROM content_ratings r
            JOIN rating_sources s ON s.id=r.rating_source_id
            WHERE s.source_name<>'tmdb' OR NOT r.content_id=ANY(:ids) ORDER BY r.id"""), {"ids": ids}).all()

    before = protected()
    report = imp.plan(conn, tmp_path, ids)
    assert report["counts"] == {"rating_and_votes": 2, "insert": 1}
    approved = imp.digest(report)

    def apply():
        return imp.apply_review(conn, tmp_path, ids, report, approved)

    receipt(tmp_path, items[0], vote_count=456)
    with pytest.raises(imp.RatingsImportError, match="Review changed"):
        apply()
    receipt(tmp_path, items[0])
    with conn.begin_nested() as nested:
        conn.execute(text("UPDATE content_ratings SET vote_count=999 WHERE content_id=:id"),
                     {"id": ids[0]})
        with pytest.raises(imp.RatingsImportError, match="Review changed"):
            apply()
        nested.rollback()

    write = imp.write_pair

    def fail(*args):
        write(*args)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(imp, "write_pair", fail)
        with pytest.raises(RuntimeError, match="interrupted"), conn.begin_nested():
            apply()
    assert imp.plan(conn, tmp_path, ids) == report
    apply()
    after = imp.plan(conn, tmp_path, ids)
    assert after["counts"] == {"unchanged": 3}
    assert all(r["existing"]["fetched_at"] == "2026-07-11 00:00:00" for r in after["rows"])
    imp.apply_review(conn, tmp_path, ids, after, imp.digest(after))
    assert imp.plan(conn, tmp_path, ids) == after and protected() == before
    item = after["rows"][0]
    stored = item["existing"]
    for drift in ({"request_path": "/movie/1"}, {"collected_at": "2024-01-01T00:00:00Z"}):
        with conn.begin_nested() as nested:
            conn.execute(text("""UPDATE content_ratings SET source_payload=source_payload || CAST(:drift AS jsonb)
                                 WHERE id=:id"""), {"drift": json.dumps(drift), "id": stored["id"]})
            assert imp.plan(conn, tmp_path, ids)["rows"][0]["action"] == "stored_conflict"
            nested.rollback()
    receipt(tmp_path, items[0], "2026-07-12T00:00:00Z", vote_count=500)
    changed = imp.plan(conn, tmp_path, ids)
    with pytest.raises(imp.RatingsImportError, match="decreases"):
        imp.apply_review(conn, tmp_path, ids, changed, imp.digest(changed))
    assert imp.plan(conn, tmp_path, ids) == changed
