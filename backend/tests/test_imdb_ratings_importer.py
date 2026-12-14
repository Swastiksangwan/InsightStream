import gzip
import importlib.util
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import text


def load_imdb_importer_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / "analytics" / "scripts" / "ingestion" / "import_imdb_ratings.py"
    spec = importlib.util.spec_from_file_location("import_imdb_ratings", script_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["import_imdb_ratings"] = module
    spec.loader.exec_module(module)
    return module


def write_ratings_tsv(path, rows):
    lines = ["tconst\taverageRating\tnumVotes"]
    lines.extend(f"{row[0]}\t{row[1]}\t{row[2]}" for row in rows)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_imdb_importer_normalizes_rating_row():
    importer = load_imdb_importer_module()
    stats = importer.ImportStats(mode="DRY RUN", ratings_file="ratings.tsv")

    record = importer.imdb_rating_from_row(
        {"tconst": "tt15398776", "averageRating": "8.3", "numVotes": "6226"},
        datetime(2026, 6, 25),
        stats,
    )

    assert record is not None
    assert record.tconst == "tt15398776"
    assert record.raw_score == 8.3
    assert record.raw_score_scale == 10
    assert record.normalized_score == 83
    assert record.vote_count == 6226
    assert record.rating_count_label == "6,226 votes"
    assert record.rating_url == "https://www.imdb.com/title/tt15398776/"
    assert record.source_payload == {
        "tconst": "tt15398776",
        "averageRating": 8.3,
        "numVotes": 6226,
    }


def test_imdb_importer_rejects_out_of_scale_instead_of_clamping():
    importer = load_imdb_importer_module()
    stats = importer.ImportStats(mode="DRY RUN", ratings_file="ratings.tsv")

    record = importer.imdb_rating_from_row(
        {"tconst": "tt9999999", "averageRating": "12", "numVotes": "100"},
        datetime(2026, 6, 25),
        stats,
    )

    assert record is None
    assert stats.skipped_ratings == 1


def test_imdb_importer_scans_only_catalog_imdb_ids(tmp_path):
    importer = load_imdb_importer_module()
    ratings_path = tmp_path / "title.ratings.tsv"
    write_ratings_tsv(
        ratings_path,
        [
            ("tt0133093", "8.7", "2100000"),
            ("tt9999999", "9.9", "1"),
        ],
    )
    stats = importer.ImportStats(mode="DRY RUN", ratings_file=str(ratings_path))

    matched = importer.scan_imdb_ratings_file(
        ratings_path,
        {"tt0133093"},
        stats,
        datetime(2026, 6, 25),
    )

    assert stats.dataset_rows_scanned == 2
    assert set(matched) == {"tt0133093"}
    assert matched["tt0133093"].normalized_score == 87


def test_imdb_importer_does_not_title_match_unmatched_tconst(tmp_path):
    importer = load_imdb_importer_module()
    ratings_path = tmp_path / "title.ratings.tsv"
    write_ratings_tsv(ratings_path, [("tt9999999", "9.9", "1")])
    stats = importer.ImportStats(mode="DRY RUN", ratings_file=str(ratings_path))

    matched = importer.scan_imdb_ratings_file(
        ratings_path,
        {"tt0133093"},
        stats,
        datetime(2026, 6, 25),
    )

    assert matched == {}
    assert stats.matched_imdb_ratings == 0


def test_imdb_importer_supports_gzip_fixture(tmp_path):
    importer = load_imdb_importer_module()
    ratings_path = tmp_path / "title.ratings.tsv.gz"
    payload = "tconst\taverageRating\tnumVotes\ntt0111161\t9.3\t3000000\n"
    with gzip.open(ratings_path, "wt", encoding="utf-8", newline="") as file_obj:
        file_obj.write(payload)
    stats = importer.ImportStats(mode="DRY RUN", ratings_file=str(ratings_path))

    matched = importer.scan_imdb_ratings_file(
        ratings_path,
        {"tt0111161"},
        stats,
        datetime(2026, 6, 25),
    )

    assert stats.dataset_rows_scanned == 1
    assert matched["tt0111161"].vote_count == 3000000


def test_imdb_importer_detects_rating_updates():
    importer = load_imdb_importer_module()
    rating = importer.ImdbRatingRecord(
        tconst="tt0133093",
        raw_score=8.7,
        raw_score_scale=10,
        normalized_score=87,
        vote_count=2100000,
        rating_count_label="2,100,000 votes",
        rating_url="https://www.imdb.com/title/tt0133093/",
        source_payload={
            "tconst": "tt0133093",
            "averageRating": 8.7,
            "numVotes": 2100000,
        },
        fetched_at=datetime(2026, 6, 25),
    )

    updates = importer.rating_update_plan(
        {
            "raw_score": 8.6,
            "raw_score_scale": 10,
            "normalized_score": 86,
            "vote_count": 2000000,
            "rating_count_label": "2,000,000 votes",
            "rating_url": None,
            "source_payload": {
                "tconst": "tt0133093",
                "averageRating": 8.6,
                "numVotes": 2000000,
            },
        },
        rating,
    )

    assert updates["raw_score"] == 8.7
    assert updates["normalized_score"] == 87
    assert updates["vote_count"] == 2100000
    assert updates["source_payload"] == rating.source_payload


def test_imdb_importer_updates_existing_rating_missing_url():
    importer = load_imdb_importer_module()
    rating = importer.ImdbRatingRecord(
        tconst="tt0133093",
        raw_score=8.7,
        raw_score_scale=10,
        normalized_score=87,
        vote_count=2100000,
        rating_count_label="2,100,000 votes",
        rating_url="https://www.imdb.com/title/tt0133093/",
        source_payload={
            "tconst": "tt0133093",
            "averageRating": 8.7,
            "numVotes": 2100000,
        },
        fetched_at=datetime(2026, 6, 25),
    )

    updates = importer.rating_update_plan(
        {
            "raw_score": 8.7,
            "raw_score_scale": 10,
            "normalized_score": 87,
            "vote_count": 2100000,
            "rating_count_label": "2,100,000 votes",
            "rating_url": None,
            "source_payload": {
                "tconst": "tt0133093",
                "averageRating": 8.7,
                "numVotes": 2100000,
            },
        },
        rating,
    )

    assert updates["rating_url"] == "https://www.imdb.com/title/tt0133093/"


@pytest.mark.parametrize("score,votes", [
    ("nan", "11"), ("0.0", "8"), ("10.1", "8"), ("8.1", "-3"),
    ("8.1", "0"), ("8.1", "1.5"), ("8.1", "2147483648"),
])
def test_invalid_source_rows_stop_scan(tmp_path, score, votes):
    importer = load_imdb_importer_module()
    path = tmp_path / "bad.tsv"
    write_ratings_tsv(path, [("tt0816692", score, votes)])
    with pytest.raises(importer.ImdbRatingsImportError, match="Invalid"):
        importer.load_snapshot(path, {"tt0816692"}, datetime(2026, 1, 1))


def test_duplicate_source_id_fails_even_outside_catalog(tmp_path):
    importer = load_imdb_importer_module()
    path = tmp_path / "duplicate.tsv"
    write_ratings_tsv(path, [("tt0816692", "8.0", 1), ("tt0816692", "8.1", 2)])
    with pytest.raises(importer.ImdbRatingsImportError, match="Duplicate"):
        importer.load_snapshot(path, set(), datetime(2026, 1, 1))


@pytest.mark.parametrize("value", ["2026-01-01", "2099-01-01T00:00:00Z", None])
def test_invalid_download_time(value):
    importer = load_imdb_importer_module()
    with pytest.raises(importer.ImdbRatingsImportError):
        importer.acquisition_time(value)


def test_namespace_release_year_and_external_identity_must_agree(tmp_path):
    importer = load_imdb_importer_module()
    item = importer.CatalogImdbId(7, "Synthetic", "series", "tt0903747", "1396", 2008)
    (tmp_path / "tv_1396_external_ids.json").write_text('{"id":1396,"imdb_id":"tt0903747"}')
    (tmp_path / "tv_1396_details.json").write_text('{"id":1396,"first_air_date":"2008-01-20"}')
    assert importer.identity_evidence(item, tmp_path)
    for change in (dict(content_type="movie"), dict(year=2009), dict(imdb_id="tt0903748")):
        assert not importer.identity_evidence(importer.replace(item, **change), tmp_path)


def fixture_plan(db_session, tmp_path):
    importer = load_imdb_importer_module()
    conn = db_session.connection()
    for item in importer.fetch_catalog_imdb_ids(conn):
        media = "movie" if item.content_type == "movie" else "tv"
        prefix = tmp_path / f"{media}_{item.tmdb_id}"
        Path(f"{prefix}_external_ids.json").write_text(json.dumps({
            "id": int(item.tmdb_id), "imdb_id": item.imdb_id}))
        date = "release_date" if media == "movie" else "first_air_date"
        Path(f"{prefix}_details.json").write_text(json.dumps({
            "id": int(item.tmdb_id), date: f"{item.year}-01-01"}))
    path = tmp_path / "new.tsv"
    write_ratings_tsv(path, [("tt1375666", "8.7", 2001), ("tt0903747", "9.1", 123)])
    when = importer.acquisition_time("2026-07-12T05:30:00+05:30")
    return importer, conn, path, when


def protected_tables(conn):
    result = []
    for name in ("ratings", "rating_sources", "users", "watched", "watch_later"):
        result.append(conn.execute(text(f"SELECT to_jsonb(t)::text FROM {name} t ORDER BY id")).all())
    result.append(conn.execute(text("""SELECT to_jsonb(r)::text FROM content_ratings r
        JOIN rating_sources s ON s.id=r.rating_source_id WHERE s.source_name <> 'imdb' ORDER BY r.id""")).all())
    return result


def test_reviewed_imdb_import_is_atomic_scoped_and_idempotent(db_session, tmp_path, monkeypatch):
    imp, conn, path, when = fixture_plan(db_session, tmp_path)
    conn.execute(text("""INSERT INTO content_ratings(content_id, rating_source_id, raw_score, raw_score_scale)
        SELECT c.id, s.id, 4.2, 5 FROM content c CROSS JOIN rating_sources s
        WHERE c.title='Inception' AND s.source_name='letterboxd'"""))
    protected = protected_tables(conn)

    def plan(time=when):
        return imp.plan(conn, path, time, directory=tmp_path, official=True)

    report, actions = plan()
    assert report["counts"] == {"insert": 2, "missing_source": 16}
    assert report == plan()[0]
    assert protected_tables(conn) == protected
    h = imp.digest(report)
    with pytest.raises(imp.ImdbRatingsImportError, match="Review changed"):
        imp.apply_review(conn, report, actions, report, "wrong")

    # Raise after the first real INSERT. No partial batch may survive rollback.
    original = imp.insert_content_rating

    def stop(*args):
        original(*args)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(imp, "insert_content_rating", stop)
        with pytest.raises(RuntimeError, match="interrupted"), conn.begin_nested():
            imp.apply_review(conn, report, actions, report, h)
    assert plan()[0] == report
    imp.apply_review(conn, report, actions, report, h)
    repeat, pending = plan()
    assert not pending and repeat["counts"]["unchanged"] == 2
    assert plan(datetime(2026, 7, 11))[0]["counts"]["stale"] == 2
    for item, _, record in actions:
        row = imp.fetch_content_rating(conn, item.content_id, report["source"]["id"])
        assert row["fetched_at"] == datetime(2026, 7, 12)
        assert row["source_payload"]["dataset_sha256"] == report["dataset"]["sha256"]
        assert row["source_payload"]["tconst"] == record.tconst
        assert row["vote_count"] == record.vote_count
    write_ratings_tsv(path, [("tt1375666", "8.2", 1000), ("tt0903747", "9.1", 124)])
    newer, updates = plan(datetime(2026, 7, 13))
    assert newer["counts"]["update_votes"] == newer["counts"]["update_rating"] == 1
    assert [r["flags"] for r in newer["rows"] if r["flags"]] == [["vote_decrease", "rating_shift"]]
    with pytest.raises(imp.ImdbRatingsImportError, match="flagged"):
        imp.apply_review(conn, newer, updates, newer, imp.digest(newer))
    imp.apply_review(conn, newer, updates, newer, imp.digest(newer), acknowledge_outliers=True)
    assert plan(datetime(2026, 7, 13))[1] == []
    assert protected_tables(conn) == protected


def test_source_conflicts_and_stale_review_are_blocked(db_session, tmp_path):
    imp, conn, path, when = fixture_plan(db_session, tmp_path)
    old, _ = imp.plan(conn, path, when, directory=tmp_path, official=True)
    write_ratings_tsv(path, [("tt0816692", "8.1", 3000)])
    changed, actions = imp.plan(conn, path, when, directory=tmp_path, official=True)
    # The seed has no trustworthy tconst in its legacy IMDb payload.
    assert changed["counts"]["provenance_conflict"] == 1
    with pytest.raises(imp.ImdbRatingsImportError, match="Review changed"):
        imp.apply_review(conn, changed, actions, old, imp.digest(old))
    with pytest.raises(imp.ImdbRatingsImportError, match="conflicts"):
        imp.apply_review(conn, changed, actions, changed, imp.digest(changed))


def test_apply_without_source_permission_is_refused_before_connection(monkeypatch):
    imp = load_imdb_importer_module()
    monkeypatch.setattr(sys, "argv", [
        "imdb", "--ratings-file", "test.tsv", "--downloaded-at", "2026-07-01T00:00:00Z",
        "--apply", "--confirm-database", "insightstream_db", "--confirm-official-source",
        "--approval-sha256", "a" * 64, "--backup-manifest", "manifest", "--review", "review",
    ])
    monkeypatch.setattr(imp, "create_engine", lambda *_: pytest.fail("Unexpected DB access"))
    assert imp.main() == 1
