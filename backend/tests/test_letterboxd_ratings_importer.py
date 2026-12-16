import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import pytest


def load_letterboxd_importer_module():
    repo_root = Path(__file__).resolve().parents[2]
    script_path = (
        repo_root / "analytics" / "scripts" / "ingestion" / "import_letterboxd_ratings_from_preview.py"
    )
    spec = importlib.util.spec_from_file_location(
        "import_letterboxd_ratings_from_preview",
        script_path,
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["import_letterboxd_ratings_from_preview"] = module
    spec.loader.exec_module(module)
    return module


class FakeResult:
    def __init__(self, row=None):
        self.row = row

    def mappings(self):
        return self

    def first(self):
        return self.row

    def all(self):
        return [self.row]


class FakeConnection:
    def __init__(self, existing_rating=None):
        self.existing_rating = existing_rating
        self.write_queries = []

    def execute(self, query, params=None):
        query_text = str(query)
        if "INSERT INTO" in query_text or "UPDATE " in query_text:
            self.write_queries.append(query_text)
            return FakeResult()
        if "FROM rating_sources" in query_text:
            return FakeResult(
                {
                    "id": 44,
                    "display_name": "Letterboxd",
                    "source_category": "audience",
                    "raw_score_scale_default": 5,
                    "weight": 0,
                    "is_active": True,
                }
            )
        if "FROM content_ratings" in query_text:
            return FakeResult(self.existing_rating)
        if "FROM content c" in query_text:
            return FakeResult(dict(id=123, title="Oppenheimer", year=2023,
                                   external_ids={"imdb": "tt15398776", "tmdb": "872585"},
                                   directors=["Christopher Nolan"]))
        if "FROM content" in query_text:
            return FakeResult(
                {"id": params["content_id"], "title": "Oppenheimer", "content_type": "movie"}
            )
        return FakeResult()


def preview_item(match_status="high_confidence"):
    return {
        "content_id": 123,
        "local_title": "Oppenheimer",
        "local_year": 2023,
        "local_directors": ["Christopher Nolan"],
        "match_status": match_status,
        "confidence_score": 0.95 if match_status == "high_confidence" else 0.7,
        "letterboxd": {
            "title": "Oppenheimer",
            "year": 2023,
            "directors": ["Christopher Nolan"],
            "url": "https://letterboxd.com/film/oppenheimer-2023/",
            "raw_score": 4.62,
            "raw_score_scale": 5,
            "normalized_score": 92.4,
            "vote_count": None,
        },
        "warnings": [],
    }


def preview_payload(items):
    return {
        "source_collected_at": "2026-06-26T12:00:00+00:00",
        "generated_at": "2026-06-28T12:00:00+00:00",
        "dataset_file": "analytics/datasets/letterboxd/letterboxd_movies.jsonl",
        "items": items,
    }


def test_letterboxd_importer_maps_rating_from_preview():
    importer = load_letterboxd_importer_module()
    stats = importer.ImportStats(mode="DRY RUN", preview_path="preview.json")

    record = importer.rating_record_from_preview_item(
        preview_item(),
        datetime(2026, 6, 28),
        include_ambiguous=False,
        dataset_file="dataset.jsonl",
        stats=stats,
    )

    assert record is not None
    assert record.raw_score == 4.62
    assert record.raw_score_scale == 5
    assert record.normalized_score == 92.4
    assert record.vote_count is None
    assert record.rating_count_label is None
    assert record.rating_url == "https://letterboxd.com/film/oppenheimer-2023/"
    assert record.source_payload == {
        "title": "Oppenheimer",
        "year": 2023,
        "directors": ["Christopher Nolan"],
        "url": "https://letterboxd.com/film/oppenheimer-2023/",
        "match_status": "high_confidence",
        "confidence_score": 0.95,
        "dataset_snapshot_source": "dataset.jsonl",
    }


def test_letterboxd_importer_skips_ambiguous_by_default():
    importer = load_letterboxd_importer_module()
    stats = importer.ImportStats(mode="DRY RUN", preview_path="preview.json")

    record = importer.rating_record_from_preview_item(
        preview_item("ambiguous"),
        datetime(2026, 6, 28),
        include_ambiguous=False,
        dataset_file="dataset.jsonl",
        stats=stats,
    )

    assert record is None
    assert stats.skipped_ambiguous_rows == 1


def test_letterboxd_importer_can_inspect_ambiguous_when_enabled():
    importer = load_letterboxd_importer_module()
    stats = importer.ImportStats(mode="DRY RUN", preview_path="preview.json")

    record = importer.rating_record_from_preview_item(
        preview_item("ambiguous"),
        datetime(2026, 6, 28),
        include_ambiguous=True,
        dataset_file="dataset.jsonl",
        stats=stats,
    )

    assert record is not None
    assert record.match_status == "ambiguous"
    assert stats.selected_ambiguous_rows == 1


def test_letterboxd_importer_skips_unmatched():
    importer = load_letterboxd_importer_module()
    stats = importer.ImportStats(mode="DRY RUN", preview_path="preview.json")

    record = importer.rating_record_from_preview_item(
        {**preview_item("unmatched"), "letterboxd": None},
        datetime(2026, 6, 28),
        include_ambiguous=True,
        dataset_file="dataset.jsonl",
        stats=stats,
    )

    assert record is None
    assert stats.skipped_unmatched_rows == 1


def test_letterboxd_importer_dry_run_does_not_write():
    importer = load_letterboxd_importer_module()
    conn = FakeConnection()

    stats = importer.process_preview(
        conn,
        preview_payload([preview_item()]),
        Path("preview.json"),
        include_ambiguous=False,
        apply=False,
    )

    assert stats.inserted_ratings == 1
    assert conn.write_queries == []


def test_letterboxd_importer_apply_writes_matching_rating():
    importer = load_letterboxd_importer_module()
    conn = FakeConnection()

    stats = importer.process_preview(
        conn,
        preview_payload([aggregate()]),
        Path("preview.json"),
        include_ambiguous=False,
        apply=True,
    )

    assert stats.inserted_ratings == 1
    assert any("INSERT INTO content_ratings" in query for query in conn.write_queries)


def test_letterboxd_importer_is_idempotent_when_existing_matches():
    importer = load_letterboxd_importer_module()
    conn = FakeConnection(
        existing_rating={
            "id": 1,
            "raw_score": 4.62,
            "raw_score_scale": 5,
            "normalized_score": 92.4,
            "vote_count": None,
            "rating_count_label": None,
            "rating_url": "https://letterboxd.com/film/oppenheimer-2023/",
            "source_payload": {
                "title": "Oppenheimer",
                "year": 2023,
                "directors": ["Christopher Nolan"],
                "url": "https://letterboxd.com/film/oppenheimer-2023/",
                "match_status": "high_confidence",
                "confidence_score": 0.95,
                "dataset_snapshot_source": "analytics/datasets/letterboxd/letterboxd_movies.jsonl",
            },
        }
    )

    stats = importer.process_preview(
        conn,
        preview_payload([preview_item()]),
        Path("preview.json"),
        include_ambiguous=False,
        apply=False,
    )

    assert stats.unchanged_ratings == 1
    assert conn.write_queries == []


def test_letterboxd_importer_does_not_store_review_text():
    importer = load_letterboxd_importer_module()
    item = {
        **preview_item(),
        "reviews": ["This review text should not be stored."],
        "letterboxd": {
            **preview_item()["letterboxd"],
            "reviews": ["Nor should this nested review text."],
        },
    }
    stats = importer.ImportStats(mode="DRY RUN", preview_path="preview.json")

    record = importer.rating_record_from_preview_item(
        item,
        datetime(2026, 6, 28),
        include_ambiguous=False,
        dataset_file="dataset.jsonl",
        stats=stats,
    )

    assert record is not None
    assert "review" not in str(record.source_payload).lower()


def test_ambiguous_letterboxd_candidates_cannot_be_applied():
    importer = load_letterboxd_importer_module()
    conn = FakeConnection()
    with pytest.raises(importer.LetterboxdRatingsImportError, match="review-only"):
        importer.process_preview(conn, preview_payload([preview_item("ambiguous")]),
                                 Path("preview.json"), True, True)
    assert conn.write_queries == []


def test_generation_time_is_not_letterboxd_source_evidence():
    importer = load_letterboxd_importer_module()
    conn = FakeConnection()
    payload = preview_payload([preview_item()])
    del payload["source_collected_at"]
    with pytest.raises(importer.LetterboxdRatingsImportError, match="source_collected_at"):
        importer.process_preview(conn, payload, Path("preview.json"), False, True)
    assert conn.write_queries == []
    assert importer.process_preview(conn, payload, Path("preview.json"), False, False).inserted_ratings == 1
    assert conn.write_queries == []


def aggregate(**overrides):
    item = preview_item()
    item["letterboxd"] = dict(title="Oppenheimer", year=2023, directors=["Christopher Nolan"],
                               url="https://letterboxd.com/film/oppenheimer-2023/",
                               film_slug="oppenheimer-2023", tmdb_id=872585, imdb_id="tt15398776",
                               letterboxd_rating=4.2, letterboxd_rating_count=12345,
                               mean_rating=3.7, num_ratings=503)
    item["letterboxd"].update(overrides)
    return item


@pytest.mark.parametrize("change", [
    {"tmdb_id": 1}, {"imdb_id": None}, {"directors": ["Other"]}, {"year": 1999},
    {"title": "Wrong film"}, {"film_slug": "colliding-url"}, {"url": "https://example.invalid/"},
])
def test_conflicting_canonical_ids_or_metadata_rejected(change):
    imp = load_letterboxd_importer_module()
    conn = FakeConnection()
    with pytest.raises(imp.LetterboxdRatingsImportError, match="identity"):
        imp.process_preview(conn, preview_payload([aggregate(**change)]), Path("test"), False, True)
    assert not conn.write_queries


@pytest.mark.parametrize("change", [
    {"letterboxd_rating": 0.4}, {"letterboxd_rating": 5.1}, {"letterboxd_rating": None},
    {"letterboxd_rating_count": 0}, {"letterboxd_rating_count": -1},
    {"letterboxd_rating_count": True}, {"letterboxd_rating_count": 1.2},
    {"raw_score_scale": 10},
])
def test_invalid_site_values_do_not_use_sample_means(change):
    imp = load_letterboxd_importer_module()
    stats = imp.ImportStats(mode="DRY RUN", preview_path="test")
    assert imp.rating_record_from_preview_item(aggregate(**change), None, False, "test", stats) is None


def test_missing_site_count_does_not_use_sample_count():
    imp = load_letterboxd_importer_module()
    stats = imp.ImportStats(mode="DRY RUN", preview_path="test")
    result = imp.rating_record_from_preview_item(
        aggregate(letterboxd_rating_count=None), None, False, "test", stats)
    assert result.raw_score == 4.2 and result.vote_count is result.rating_count_label is None
    item = aggregate()
    del item["letterboxd"]["letterboxd_rating"]
    assert imp.rating_record_from_preview_item(item, None, False, "test", stats) is None


def test_aggregate_pair_round_trip_isolated(db_session):
    imp = load_letterboxd_importer_module()
    conn = db_session.connection()
    movie = next(m for m in imp.read_local_movies(conn) if m.title == "Interstellar")
    assert movie.directors
    item = aggregate(title=movie.title, directors=movie.directors, year=movie.year,
                     imdb_id=movie.external_ids["imdb"], tmdb_id=int(movie.external_ids["tmdb"]),
                     film_slug="interstellar", url="https://letterboxd.com/film/interstellar/")
    item.update(content_id=movie.content_id, local_title=movie.title, local_year=movie.year)
    payload = preview_payload([item])
    assert imp.process_preview(conn, payload, Path("fixture"), False, True).inserted_ratings == 1
    source = imp.fetch_rating_source(conn, "letterboxd")
    row = imp.fetch_content_rating(conn, movie.content_id, source["id"])
    assert source["weight"] == 0 and row["normalized_score"] == 84
    assert row["vote_count"] == 12345 and row["rating_count_label"] == "12,345 ratings"
    assert "mean_rating" not in row["source_payload"]
    assert imp.process_preview(conn, payload, Path("fixture"), False, True).unchanged_ratings == 1
    payload["source_collected_at"] = "2026-07-25T00:00:00Z"
    assert imp.process_preview(conn, payload, Path("fixture"), False, True).updated_ratings == 1
    assert imp.fetch_content_rating(conn, movie.content_id, source["id"])["fetched_at"] == datetime(2026, 7, 25)
    item["letterboxd"].update(letterboxd_rating_count=None)
    payload["source_collected_at"] = "2026-07-29T00:00:00Z"
    with pytest.raises(imp.LetterboxdRatingsImportError, match="conflicting"):
        imp.process_preview(conn, payload, Path("fixture"), False, True)
