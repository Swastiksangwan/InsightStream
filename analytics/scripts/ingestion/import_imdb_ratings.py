#!/usr/bin/env python3
"""Review a local IMDb snapshot against verified catalog identities.

Read-only by default. See docs/data_ingestion_pipeline.md for acquisition
evidence, permissions, backup and reviewed transaction requirements.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable

import psycopg2
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from analytics.scripts.common.paths import REPO_ROOT, ensure_backend_import_path

ensure_backend_import_path()
from scripts.database_snapshot import digest
from scripts.migration_database import target_url, verify_target
from scripts.migration_management import verify_development_backup

DATABASE = "insightstream_db"
CACHE = REPO_ROOT / "analytics/raw/tmdb"


@dataclass(frozen=True)
class CatalogImdbId:
    content_id: int
    title: str
    content_type: str
    imdb_id: str
    tmdb_id: str
    year: int


@dataclass(frozen=True)
class ImdbRatingRecord:
    tconst: str
    raw_score: float
    raw_score_scale: float
    normalized_score: float
    vote_count: int
    rating_count_label: str
    rating_url: str
    source_payload: dict[str, Any]
    fetched_at: datetime


@dataclass
class ImportStats:
    mode: str
    ratings_file: str
    dataset_rows_scanned: int = 0
    matched_imdb_ratings: int = 0
    skipped_ratings: int = 0
    warnings: list[str] = field(default_factory=list)


class ImdbRatingsImportError(RuntimeError):
    pass


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Dry-run or apply IMDb ratings from a local official "
            "title.ratings.tsv dataset file."
        )
    )
    parser.add_argument(
        "--ratings-file",
        required=True,
        help="Path to IMDb title.ratings.tsv or title.ratings.tsv.gz.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write IMDb ratings to PostgreSQL. Without this flag, no DB writes occur.",
    )
    parser.add_argument("--downloaded-at", required=True, help="Verified acquisition time with UTC offset")
    parser.add_argument("--previous-file", type=Path, help="Prior snapshot for review only")
    parser.add_argument("--confirm-official-source", action="store_true")
    parser.add_argument("--review", type=Path, help="New private file on preview, reviewed file on apply")
    parser.add_argument("--approval-sha256")
    parser.add_argument("--confirm-database", choices=[DATABASE])
    parser.add_argument("--confirm-usage", choices=["individual-personal-noncommercial", "licensed"])
    parser.add_argument("--acknowledge-outliers", action="store_true")
    parser.add_argument("--backup-manifest", type=Path)
    return parser.parse_args()


def relative_path(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def resolve_path(path_value: str) -> Path:
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path


def clean_text(value: Any) -> str | None:
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def clean_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value)
        except ValueError:
            return None
    return None


def clean_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def values_equal(left: Any, right: Any) -> bool:
    if isinstance(left, Decimal):
        left = float(left)
    if isinstance(right, Decimal):
        right = float(right)
    if isinstance(left, float) or isinstance(right, float):
        if left is None or right is None:
            return left is right
        return round(float(left), 3) == round(float(right), 3)
    return left == right


def json_equal(left: Any, right: Any) -> bool:
    return json.dumps(left, sort_keys=True, default=str) == json.dumps(
        right,
        sort_keys=True,
        default=str,
    )


def json_param(value: dict[str, Any] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True)


def format_vote_count(vote_count: int | None) -> str | None:
    if vote_count is None:
        return None
    return f"{vote_count:,} votes"


def imdb_title_url(tconst: str) -> str:
    return f"https://www.imdb.com/title/{tconst}/"


def open_ratings_file(path: Path):
    if not path.exists():
        raise ImdbRatingsImportError(f"Missing IMDb ratings file: {relative_path(path)}")
    if path.suffix == ".gz":
        return gzip.open(path, mode="rt", encoding="utf-8", newline="")
    return path.open(mode="r", encoding="utf-8", newline="")


def imdb_rating_from_row(
    row: dict[str, Any],
    fetched_at: datetime,
    stats: ImportStats,
) -> ImdbRatingRecord | None:
    tconst = clean_text(row.get("tconst"))
    raw_score = clean_float(row.get("averageRating"))
    vote_count = clean_int(row.get("numVotes"))

    if not re.fullmatch(r"tt[0-9]{7,}", tconst or ""):
        stats.skipped_ratings += 1
        stats.warnings.append("IMDb row missing or invalid tconst; skipped.")
        return None
    if raw_score is None or not 1 <= raw_score <= 10:
        stats.skipped_ratings += 1
        stats.warnings.append(f"{tconst}: invalid averageRating; skipped.")
        return None
    if vote_count is None or not 1 <= vote_count <= 2147483647:
        stats.skipped_ratings += 1
        stats.warnings.append(f"{tconst}: invalid numVotes; skipped.")
        return None

    normalized_score = raw_score * 10

    return ImdbRatingRecord(
        tconst=tconst,
        raw_score=raw_score,
        raw_score_scale=10,
        normalized_score=round(normalized_score, 2),
        vote_count=vote_count,
        rating_count_label=format_vote_count(vote_count) or "",
        rating_url=imdb_title_url(tconst),
        source_payload={
            "tconst": tconst,
            "averageRating": raw_score,
            "numVotes": vote_count,
        },
        fetched_at=fetched_at,
    )


def scan_imdb_ratings_file(
    path: Path,
    catalog_imdb_ids: set[str],
    stats: ImportStats,
    fetched_at: datetime,
) -> dict[str, ImdbRatingRecord]:
    matched: dict[str, ImdbRatingRecord] = {}

    with open_ratings_file(path) as file_obj:
        if file_obj.readline().rstrip("\r\n") != "tconst\taverageRating\tnumVotes":
            raise ImdbRatingsImportError("Unexpected IMDb TSV header.")
        seen = set()
        for line in file_obj:
            stats.dataset_rows_scanned += 1
            fields = line.rstrip("\r\n").split("\t")
            if (len(fields) != 3 or not re.fullmatch(r"tt[0-9]{7,}", fields[0])
                    or not re.fullmatch(r"(?:[1-9]\.[0-9]|10\.0)", fields[1])
                    or not re.fullmatch(r"[0-9]{1,10}", fields[2])
                    or not 1 <= int(fields[2]) <= 2147483647):
                raise ImdbRatingsImportError(f"Invalid IMDb row at line {stats.dataset_rows_scanned + 1}.")
            tconst, score, votes = fields
            if tconst in seen:
                raise ImdbRatingsImportError(f"Duplicate IMDb ID {tconst}.")
            seen.add(tconst)
            if tconst in catalog_imdb_ids:
                row = dict(tconst=tconst, averageRating=score, numVotes=votes)
                record = imdb_rating_from_row(row, fetched_at, stats)
                if not record:
                    raise ImdbRatingsImportError(f"Invalid IMDb row for {tconst}.")
                matched[tconst] = record
        if not seen:
            raise ImdbRatingsImportError("Empty IMDb snapshot.")

    stats.matched_imdb_ratings = len(matched)
    return matched


def fetch_catalog_imdb_ids(conn: Any) -> list[CatalogImdbId]:
    rows = conn.execute(text("""
        SELECT c.id AS content_id, c.title, c.content_type, c.year,
               i.external_id AS imdb_id, t.external_id AS tmdb_id
        FROM public.content c
        LEFT JOIN public.external_ids i ON i.content_id=c.id AND i.source_name='imdb'
        LEFT JOIN public.external_ids t ON t.content_id=c.id AND t.source_name='tmdb'
        ORDER BY c.id
    """)).mappings()
    return [CatalogImdbId(**row) for row in rows]


def fetch_rating_source(conn: Any, source_name: str):
    return conn.execute(
        text(
            """
            SELECT id, display_name, source_category, raw_score_scale_default, weight, is_active
            FROM rating_sources
            WHERE source_name = :source_name;
            """
        ),
        {"source_name": source_name},
    ).mappings().first()


def fetch_content_rating(conn: Any, content_id: int, rating_source_id: int):
    return conn.execute(
        text(
            """
            SELECT
                id,
                raw_score,
                raw_score_scale,
                normalized_score,
                vote_count,
                rating_count_label,
                rating_url,
                source_payload, fetched_at, updated_at
            FROM content_ratings
            WHERE content_id = :content_id
              AND rating_source_id = :rating_source_id;
            """
        ),
        {
            "content_id": content_id,
            "rating_source_id": rating_source_id,
        },
    ).mappings().first()


def rating_update_plan(existing: dict[str, Any], rating: ImdbRatingRecord) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    comparable_fields = {
        "raw_score": rating.raw_score,
        "raw_score_scale": rating.raw_score_scale,
        "normalized_score": rating.normalized_score,
        "vote_count": rating.vote_count,
        "rating_count_label": rating.rating_count_label,
        "rating_url": rating.rating_url,
    }

    for field_name, preview_value in comparable_fields.items():
        if not values_equal(existing.get(field_name), preview_value):
            updates[field_name] = preview_value

    if not json_equal(existing.get("source_payload"), rating.source_payload):
        updates["source_payload"] = rating.source_payload

    if updates:
        updates["fetched_at"] = rating.fetched_at

    return updates


def insert_content_rating(
    conn: Any,
    catalog_item: CatalogImdbId,
    rating_source_id: int,
    rating: ImdbRatingRecord,
) -> None:
    conn.execute(
        text(
            """
            INSERT INTO content_ratings (
                content_id,
                rating_source_id,
                raw_score,
                raw_score_scale,
                normalized_score,
                vote_count,
                rating_count_label,
                rating_url,
                source_payload,
                fetched_at
            )
            VALUES (
                :content_id,
                :rating_source_id,
                :raw_score,
                :raw_score_scale,
                :normalized_score,
                :vote_count,
                :rating_count_label,
                :rating_url,
                CAST(:source_payload AS JSONB),
                :fetched_at
            );
            """
        ),
        {
            "content_id": catalog_item.content_id,
            "rating_source_id": rating_source_id,
            "raw_score": rating.raw_score,
            "raw_score_scale": rating.raw_score_scale,
            "normalized_score": rating.normalized_score,
            "vote_count": rating.vote_count,
            "rating_count_label": rating.rating_count_label,
            "rating_url": rating.rating_url,
            "source_payload": json_param(rating.source_payload),
            "fetched_at": rating.fetched_at,
        },
    )


def update_content_rating(
    conn: Any,
    rating_id: int,
    source_id: int,
    updates: dict[str, Any],
) -> None:
    set_clauses = []
    params: dict[str, Any] = {"rating_id": rating_id, "source_id": source_id}

    for field_name, value in updates.items():
        if field_name == "source_payload":
            set_clauses.append("source_payload = CAST(:source_payload AS JSONB)")
            params[field_name] = json_param(value)
        else:
            set_clauses.append(f"{field_name} = :{field_name}")
            params[field_name] = value

    set_clauses.append("updated_at = CURRENT_TIMESTAMP")

    conn.execute(
        text(
            f"""
            UPDATE content_ratings
            SET {", ".join(set_clauses)}
            WHERE id = :rating_id AND rating_source_id = :source_id;
            """
        ),
        params,
    )


def duplicate_imdb_ids(catalog_items: Iterable[CatalogImdbId]) -> dict[str, list[str]]:
    seen: dict[str, list[str]] = {}
    for item in catalog_items:
        seen.setdefault(item.imdb_id, []).append(item.title)
    return {imdb_id: titles for imdb_id, titles in seen.items() if len(titles) > 1}


def acquisition_time(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if timestamp.tzinfo is None or timestamp > datetime.now(timezone.utc):
            raise ValueError
        # content_ratings.fetched_at is a timestamp without time zone, in UTC.
        return timestamp.astimezone(timezone.utc).replace(tzinfo=None)
    except (AttributeError, ValueError, OverflowError):
        raise ImdbRatingsImportError("Require a nonfuture, offset-aware download time.") from None


def identity_evidence(item: CatalogImdbId, directory: Path):
    """The ratings TSV has neither a year nor a media type. Check the crosswalk."""
    media = {"movie": "movie", "series": "tv"}.get(item.content_type)
    if (not media or not re.fullmatch(r"tt[0-9]{7,}", item.imdb_id or "")
            or not re.fullmatch(r"[1-9][0-9]*", item.tmdb_id or "")):
        return None
    prefix = f"{media}_{item.tmdb_id}"
    try:
        ids = json.loads((directory / f"{prefix}_external_ids.json").read_bytes())
        details = json.loads((directory / f"{prefix}_details.json").read_bytes())
        date = details["release_date" if media == "movie" else "first_air_date"]
        if (ids["id"] != int(item.tmdb_id) or details["id"] != ids["id"]
                or ids["imdb_id"] != item.imdb_id or details.get("imdb_id") not in (None, item.imdb_id)
                or not item.year or date[:4] != str(item.year)):
            return None
        return digest([ids, details])
    except (OSError, KeyError, TypeError, ValueError):
        return None


def load_snapshot(path, ids, when):
    """Reject replacement during the scan. The plan holds the actual parsed rows."""
    fingerprint = hashlib.sha256(path.read_bytes()).hexdigest()
    stats = ImportStats(mode="SCAN", ratings_file=path.name)
    records = scan_imdb_ratings_file(path, ids, stats, when)
    if hashlib.sha256(path.read_bytes()).hexdigest() != fingerprint:
        raise ImdbRatingsImportError("Dataset changed during comparison.")
    return records, dict(filename=path.name, sha256=fingerprint, rows=stats.dataset_rows_scanned)


def classify(existing, proposed, fingerprint):
    if not existing:
        return "insert"
    old = existing["source_payload"] or {}
    if (not isinstance(old, dict) or old.get("tconst") != proposed.tconst
            or existing["rating_url"] != proposed.rating_url or existing["raw_score_scale"] != 10
            or not isinstance(old.get("averageRating"), (float, int))
            or not values_equal(old.get("averageRating"), existing["raw_score"])
            or old.get("numVotes") != existing["vote_count"]
            or existing["raw_score"] is None or existing["vote_count"] is None
            or not existing["fetched_at"]):
        return "provenance_conflict"
    if old.get("downloaded_at") and old["downloaded_at"] != existing["fetched_at"].isoformat() + "Z":
        return "provenance_conflict"
    if proposed.fetched_at < existing["fetched_at"]:
        return "stale"
    if not rating_update_plan(existing, proposed):
        return "unchanged"
    if (proposed.fetched_at == existing["fetched_at"]
            or old.get("dataset_sha256") == fingerprint):
        return "provenance_conflict"
    if not values_equal(existing["raw_score"], proposed.raw_score):
        return "update_rating"
    if existing["vote_count"] != proposed.vote_count:
        return "update_votes"
    return "update_provenance"


def plan(conn, path, when, *, previous=None, directory=CACHE, official=False):
    source = fetch_rating_source(conn, "imdb")
    if not source or source["raw_score_scale_default"] != 10 or not source["is_active"]:
        raise ImdbRatingsImportError("Expected an existing active ten-point IMDb source.")
    catalog = fetch_catalog_imdb_ids(conn)
    if not catalog or duplicate_imdb_ids(catalog) or len({c.tmdb_id for c in catalog}) != len(catalog):
        raise ImdbRatingsImportError("Empty catalog or ambiguous catalog IMDb identifiers.")
    ids = {item.imdb_id for item in catalog}
    matches, evidence = load_snapshot(path, ids, when)
    prior, historical = load_snapshot(previous, ids, when) if previous else ({}, None)
    evidence.update(downloaded_at=when.isoformat() + "Z", publication_date=None,
                    official_source_confirmed=official)
    actions, rows = [], []
    for item in catalog:
        existing = fetch_content_rating(conn, item.content_id, source["id"])
        current = dict(existing) if existing else None
        record = matches.get(item.imdb_id)
        crosswalk = identity_evidence(item, directory)
        flags = []
        if not crosswalk:
            action = "identity_conflict"
        elif not record:
            action = "missing_source"
        else:
            record = replace(record, source_payload={
                **record.source_payload, "dataset_sha256": evidence["sha256"],
                "downloaded_at": evidence["downloaded_at"], "dataset_filename": path.name,
            })
            action = classify(current, record, evidence["sha256"])
            baseline = prior.get(item.imdb_id)
            if action.startswith("update") or action == "insert":
                comparisons = []
                if current:
                    comparisons.append((current["raw_score"], current["vote_count"]))
                if baseline:
                    comparisons.append((baseline.raw_score, baseline.vote_count))
                if any(votes > record.vote_count for _, votes in comparisons):
                    flags.append("vote_decrease")
                if any(abs(Decimal(str(score)) - Decimal(str(record.raw_score))) >= Decimal("0.3")
                       for score, _ in comparisons):
                    flags.append("rating_shift")
                actions.append((item, current, record))
        rows.append(dict(**vars(item), identity_sha256=crosswalk, action=action, flags=flags,
                         existing=current, proposed=vars(record) if record else None))
    report = dict(format="imdb-review-v1", database=conn.execute(text("SELECT current_database()")).scalar_one(),
                  source=dict(source), dataset=evidence, previous=historical,
                  counts=dict(Counter(row["action"] for row in rows)), rows=rows)
    return json.loads(json.dumps(report, default=str)), actions


def apply_review(conn, report, actions, approved, approval_hash, *, acknowledge_outliers=False):
    if digest(report) != approval_hash or approved != report:
        raise ImdbRatingsImportError("Review changed or approval digest missing. Preview again.")
    if not report["dataset"]["official_source_confirmed"]:
        raise ImdbRatingsImportError("Confirm official acquisition before import.")
    if set(report["counts"]) & {"identity_conflict", "stale", "provenance_conflict"}:
        raise ImdbRatingsImportError("Resolve conflicts or older evidence before applying.")
    if any(row["flags"] for row in report["rows"]) and not acknowledge_outliers:
        raise ImdbRatingsImportError("Review flagged vote decreases and rating shifts first.")
    source_id = report["source"]["id"]
    for item, existing, record in actions:
        if existing:
            update_content_rating(conn, existing["id"], source_id, rating_update_plan(existing, record))
        else:
            insert_content_rating(conn, item, source_id, record)
        saved = fetch_content_rating(conn, item.content_id, source_id)
        if (not saved or rating_update_plan(saved, record) or saved["fetched_at"] != record.fetched_at):
            raise ImdbRatingsImportError("Stored IMDb record failed verification.")


def main() -> int:
    args = parse_args()
    try:
        when = acquisition_time(args.downloaded_at)
        path = resolve_path(args.ratings_file)
        if args.apply:
            if not (args.confirm_database == DATABASE and args.approval_sha256 and args.review
                    and args.confirm_usage and args.confirm_official_source and args.backup_manifest):
                raise ImdbRatingsImportError("Apply requires database, permission, origin, backup and review approval.")
            approved = json.loads(args.review.read_text())
            verify_development_backup(args.backup_manifest)
        engine = create_engine(target_url(DATABASE))
        with engine.begin() as conn:
            if not args.apply:
                conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            conn.execute(text("SET LOCAL search_path=pg_catalog,public"))
            conn.execute(text("SET LOCAL timezone='UTC'"))
            verify_target(conn.connection.driver_connection, DATABASE, write=args.apply)
            if args.apply:
                conn.execute(text("SET LOCAL lock_timeout='3s'"))
                conn.execute(text("LOCK TABLE public.content, public.external_ids, public.rating_sources "
                                  "IN SHARE MODE"))
                conn.execute(text("LOCK TABLE public.content_ratings IN SHARE ROW EXCLUSIVE MODE"))
            report, actions = plan(conn, path, when, previous=args.previous_file,
                                   official=args.confirm_official_source)
            if args.apply:
                apply_review(conn, report, actions, approved, args.approval_sha256,
                             acknowledge_outliers=args.acknowledge_outliers)
            elif args.review:
                output = args.review.expanduser().resolve()
                if REPO_ROOT in output.parents:
                    raise ImdbRatingsImportError("Save private reviews outside the repository.")
                with os.fdopen(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600),
                               "w", encoding="utf-8") as handle:
                    json.dump(report, handle, indent=2, ensure_ascii=False)
        print(json.dumps(dict(mode="apply" if args.apply else "preview", counts=report["counts"],
                              dataset=report["dataset"], approval_sha256=digest(report),
                              flagged_ids=[r["content_id"] for r in report["rows"] if r["flags"]],
                              usage_confirmed=bool(args.confirm_usage)), indent=2))
        return 0
    except ImdbRatingsImportError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, RuntimeError, SQLAlchemyError, psycopg2.Error, EOFError, KeyError, TypeError):
        print("IMDb operation refused. Check local data, target, backup and review.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
