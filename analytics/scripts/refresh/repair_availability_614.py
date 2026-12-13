"""One reviewed historical duplicate correction. No provider HTTP or collection-state writes."""

import argparse
import hashlib
import json
from pathlib import Path
import sys

from psycopg2 import Error as PostgreSQLError
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from analytics.scripts.ingestion.availability_reconciliation import LOCK_NAMESPACE, require_schema, target_name
from analytics.scripts.ingestion.availability_snapshot import SnapshotError, digest
from scripts.migration_database import target_url, verify_target
from scripts.migration_management import inspect, verify_development_backup


TARGET = "insightstream_db"
# Exact December 13 IN evidence. Both movies independently list 614 and 2336.
EVIDENCE = {
    "167-IN.snapshot.json": "ae38bfdeb812f38ca7360c35dde21e71dfc26a1b23e9da0803724c16958fc28a",
    "183-IN.snapshot.json": "f81f2996ce71dd1defbf776d069a2a01da09fa0a62e7b72416d879ec365ac1fa",
    "movie-directory-IN.json": "4b89084178940435e9e4f0888d271129e163318aaad0290a5d7fa2b39e55d4ed",
    "movie-directory-IN.meta.json": "eb18cf62b4e613ba374b36ff62fb0d109b53a8f47997c68be9afb9c73c046865",
}
MOVIES = [(167, "Guardians of the Galaxy Vol. 3", 447365), (183, "Inside Out 2", 1022789)]
PLATFORMS = [(65, "JioHotstar", "ott"), (80, "VI movies and tv", "ott")]
REMOVE = {2081, 2082}


def original(offer, content, platform, priority, timestamp):
    return dict(id=offer, content_id=content, platform_id=platform, display_priority=priority,
                source_name="tmdb", region_code="IN", source_provider_id="614",
                availability_type="streaming", source_url=None, fetched_at=timestamp, updated_at=timestamp)


EXPECTED = [
    original(1524, 167, 80, 35, "2026-06-23T13:44:40.878732"),
    original(1803, 183, 80, 35, "2026-06-23T13:44:40.878732"),
    original(2081, 167, 65, 36, "2026-07-14T21:19:20.465133"),
    original(2082, 183, 65, 36, "2026-07-14T23:44:46.351398"),
]


def _lock(conn):
    conn.execute(text("SET LOCAL lock_timeout='3s'"))
    conn.execute(text("SET LOCAL statement_timeout='20s'"))
    for key in (0, 167, 183):
        conn.execute(text("SELECT pg_advisory_xact_lock(:ns,:key)"), {"ns": LOCK_NAMESPACE, "key": key})
    conn.execute(text("""LOCK TABLE public.content_availability, public.content_availability_fetch_state,
        public.platforms, public.content, public.external_ids IN SHARE ROW EXCLUSIVE MODE"""))


def _checked_rows(conn):
    require_schema(conn)
    movies = conn.execute(text("""SELECT c.id,c.title,c.tmdb_id FROM public.content c
        JOIN public.external_ids e ON e.content_id=c.id AND e.source_name='tmdb'
            AND e.external_id=c.tmdb_id::text
        WHERE c.id IN (167,183) AND c.content_type='movie' ORDER BY c.id""")).all()
    platforms = conn.execute(text("""SELECT id,name,platform_type FROM public.platforms
        WHERE id IN (65,80) ORDER BY id""")).all()
    rows = conn.execute(text("""SELECT to_jsonb(a) FROM public.content_availability a
        WHERE id IN (1524,1803,2081,2082) OR (content_id IN (167,183) AND region_code='IN'
          AND source_name='tmdb' AND source_provider_id='614' AND availability_type='streaming')
        ORDER BY id""")).scalars().all()
    verified = conn.execute(text("""SELECT 1 FROM public.content_availability_fetch_state
        WHERE content_id IN (167,183) AND source_name='tmdb' AND region_code='IN'""")).first()
    if movies != MOVIES or platforms != PLATFORMS or rows != EXPECTED or verified:
        raise SnapshotError("Historical identities, offers or collection state changed")
    return rows


def _delete_checked(conn):
    # Caller holds the provider, title and table locks for this transaction.
    conn.execute(text("""SELECT id FROM public.content_availability
        WHERE id IN (1524,1803,2081,2082) ORDER BY id FOR UPDATE"""))
    _checked_rows(conn)
    deleted = conn.execute(text("""DELETE FROM public.content_availability
        WHERE (id,content_id) IN ((2081,167),(2082,183)) AND platform_id=65
          AND region_code='IN' AND availability_type='streaming'
          AND source_name='tmdb' AND source_provider_id='614' RETURNING id""")).scalars().all()
    if set(deleted) != REMOVE:
        raise SnapshotError("Unexpected repair result")


def _state(conn, exclude_suspects=False):
    where = "WHERE id NOT IN (2081,2082)" if exclude_suspects else ""
    offers = conn.execute(text(f"""SELECT to_jsonb(a)::text FROM public.content_availability a
        {where} ORDER BY id""")).scalars().all()
    platforms = conn.execute(text("SELECT to_jsonb(p)::text FROM public.platforms p ORDER BY id")).scalars().all()
    states = conn.execute(text("""SELECT to_jsonb(s)::text FROM public.content_availability_fetch_state s
        ORDER BY content_id,source_name,region_code""")).scalars().all()
    return {"offers": len(offers), "sha256": digest([offers, platforms, states])}


def _review(conn):
    rows = _checked_rows(conn)
    before = _state(conn)
    if before["offers"] != 2515:
        raise SnapshotError("Unexpected historical offer count. Stop and reassess.")
    return {"database": TARGET, "remove": sorted(REMOVE), "preserve": [1524, 1803],
            "original_rows": rows, "row_sha256": digest(rows), "evidence": EVIDENCE,
            "before": before, "after": _state(conn, exclude_suspects=True)}


def _execute_review(conn, approval):
    _lock(conn)
    report = _review(conn)
    if approval != digest(report):
        raise SnapshotError("Incorrect or stale approval. Review again.")
    _delete_checked(conn)
    if _state(conn) != report["after"]:
        raise SnapshotError("Unexpected changes. Rolling back.")
    return report


def run(args):
    write = args.action == "apply"
    if args.database != TARGET or (write and (args.confirm_database != TARGET
            or not args.approval_sha256 or not args.backup_manifest)):
        raise SnapshotError("Exact development target, approval and verified backup required")
    for filename, expected in EVIDENCE.items():
        if hashlib.sha256((args.evidence_dir / filename).read_bytes()).hexdigest() != expected:
            raise SnapshotError("Reviewed provider evidence changed")
    url = target_url(TARGET)
    if target_name(url) != TARGET:
        raise SnapshotError("Unexpected database target")
    if write:
        verify_development_backup(args.backup_manifest)
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            if not write:
                conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            conn.execute(text("SET LOCAL timezone='UTC'"))
            conn.execute(text("SET LOCAL search_path=pg_catalog,public"))
            raw = conn.connection.driver_connection
            verify_target(raw, TARGET, write=write)
            state = inspect(raw, TARGET)
            if state["applied_versions"] != [16, 17] or state["pending"]:
                raise SnapshotError("Expected current migration 017")
            report = _execute_review(conn, args.approval_sha256) if write else _review(conn)
        return {**report, "approval_sha256": digest(report), "database_writes": write}
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("preview", "apply"))
    parser.add_argument("--database", required=True, choices=(TARGET,))
    parser.add_argument("--evidence-dir", required=True, type=Path)
    parser.add_argument("--confirm-database")
    parser.add_argument("--approval-sha256")
    parser.add_argument("--backup-manifest", type=Path)
    args = parser.parse_args()
    try:
        print(json.dumps(run(args), indent=2))
    except SnapshotError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except (PostgreSQLError, SQLAlchemyError, OSError, RuntimeError, ValueError, KeyError):
        print("Repair stopped. Check evidence, database identity, schema and verified backup.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
