"""Bounded availability assessment, collection, review and explicitly approved apply.

Only `fetch --network` permits HTTP. Fetch writes cache/preview files, never DB
state. Preview uses a read-only transaction. Apply consumes the exact saved
snapshot and review; it never refetches. One invocation targets one region/title.
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from analytics.scripts.common.paths import ensure_backend_import_path
from analytics.scripts.ingestion import fetch_tmdb_sample as tmdb
from analytics.scripts.ingestion.availability_snapshot import (
    FORMAT, SUPPORTED_REGIONS, SnapshotError, decode_provider_response, identity,
)
from analytics.scripts.ingestion.availability_reconciliation import reconcile, target_name


def eligibility(content, state, now, forced=False):
    """Availability-specific operator cadence, not a scheduler or series policy."""
    if forced:
        return True, "forced_recheck"
    if state and state["last_status"] == "failed":
        if not state["retryable"] or state["consecutive_failure_count"] >= 3:
            return False, "manual_review_required"
        due = state["last_attempted_at"] + timedelta(hours=min(2 ** state["consecutive_failure_count"], 24))
        return due <= now, "provider_retry_due" if due <= now else "provider_retry_waiting"
    if not state or not state["last_successful_at"]:
        return True, "never_verified_for_region"
    release = content.get("release_date")
    days = (release - now.date()).days if release else None
    cadence = 1 if days is not None and -30 <= days <= 90 else 7
    due = state["last_successful_at"] + timedelta(days=cadence)
    return due <= now, "stale" if due <= now else "fresh_empty" if state["successful_empty"] else "fresh"


def read_targets(database_url, region, content_id=None):
    target_name(database_url)
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn, conn.begin():
            conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            conn.execute(text("SET LOCAL timezone='UTC'"))
            available = conn.execute(text("SELECT to_regclass('public.content_availability_fetch_state')")).scalar_one() is not None
            states = {r["content_id"]: dict(r) for r in conn.execute(text("""SELECT * FROM public.content_availability_fetch_state
                WHERE source_name='tmdb' AND region_code=:region"""), {"region": region}).mappings()} if available else {}
            rows = [dict(r) for r in conn.execute(text("""SELECT c.id,c.title,c.content_type,c.release_date,e.external_id tmdb_id,
                (SELECT count(*) FROM public.content_availability a WHERE a.content_id=c.id AND a.source_name='tmdb' AND a.region_code=:region) historical_offers
                FROM public.content c JOIN public.external_ids e ON e.content_id=c.id AND e.source_name='tmdb'
                WHERE (:id IS NULL OR c.id=:id) ORDER BY c.id"""), {"id": content_id, "region": region}).mappings()]
            return rows, states, available
    finally:
        engine.dispose()


def collect(target, region, *, token=None, network=False, offline=False, cache_dir=tmdb.RAW_OUTPUT_DIR):
    item = {"format": FORMAT, "content_id": target["id"], "content_type": target["content_type"],
            "tmdb_id": int(target["tmdb_id"]), "region_code": region, "source_name": "tmdb"}
    path = identity(item)
    media = "movie" if item["content_type"] == "movie" else "tv"
    # Older cache entries may have lost duplicate keys before validation.
    cache = cache_dir / f"{media}_{item['tmdb_id']}_watch_providers_v2.json"
    try:
        tmdb.fetch_or_reuse_json(path, cache, token if network else None, network,
                                cache_max_age_seconds=3600, offline=offline,
                                response_decoder=decode_provider_response)
    except tmdb.TmdbLocalPreconditionError:
        # No request was made; no failed provider receipt or DB state is created.
        raise SnapshotError("blocked: compatible cache/credentials required; no provider attempt recorded") from None
    except tmdb.TmdbFetchError as exc:
        if exc.status_code is None and exc.failure_class != "network_transient":
            raise SnapshotError("incomplete: no usable provider response; existing offers and collection state retained") from None
        return {**item, "outcome": "failed", "attempted_at": datetime.now(timezone.utc).isoformat(),
                "provenance": {"source": "tmdb", "request_path": path, "request_parameters": {},
                    "request_signature": tmdb.build_request_signature(path, None), "response_status": exc.status_code}}
    proof = json.loads(tmdb.cache_metadata_path(cache).read_text())
    # Keep only nonsecret request/response evidence, never credentials or headers.
    proof = {key: proof.get(key) for key in ("source", "fetched_at", "request_path", "request_parameters",
                                           "request_signature", "response_status", "response_sha256")}
    return {**item, "outcome": "response", "raw_response": cache.read_text(), "provenance": proof}


def database_url(name):
    # Reuse local recovery/migration target resolution; no secret-bearing CLI URL.
    ensure_backend_import_path()
    from scripts.migration_database import target_url
    return target_url(name)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("assess", "fetch", "preview", "apply"))
    parser.add_argument("--database", required=True, help="Exact known local database name")
    parser.add_argument("--content-id", type=tmdb.positive_int)
    parser.add_argument("--region", choices=sorted(SUPPORTED_REGIONS), help="Defaults to IN for assessment/fetch; snapshot scope otherwise")
    parser.add_argument("--limit", type=tmdb.positive_int, default=10)
    parser.add_argument("--force", action="store_true", help="Assessment only; include an otherwise fresh target")
    cache = parser.add_mutually_exclusive_group()
    cache.add_argument("--network", action="store_true", help="FETCH ONLY: explicitly permit one endpoint plus bounded retries")
    cache.add_argument("--offline", action="store_true", help="FETCH ONLY: verified cache replay, no HTTP")
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--review", type=Path)
    parser.add_argument("--approval-sha256")
    parser.add_argument("--confirm-database")
    args = parser.parse_args(argv)
    region = args.region or "IN"
    if args.force and args.command != "assess":
        parser.error("--force is assessment-only")
    if (args.network or args.offline) and args.command != "fetch":
        parser.error("Network/cache options are supported only by fetch")
    try:
        url = database_url(args.database)
        if args.command in {"assess", "fetch"}:
            rows, states, available = read_targets(url, region, args.content_id)
            if args.command == "assess":
                result = []
                for row in rows:
                    selected, reason = eligibility(row, states.get(row["id"]), datetime.now(timezone.utc), args.force)
                    if selected or args.content_id:
                        result.append({**row, "region_code": region, "selected": selected, "reason": reason,
                                       "last_successful_source_collection": (states.get(row["id"]) or {}).get("last_successful_at")})
                print(json.dumps({"migration_017_available": available, "database_writes": False,
                                  "targets": result[:args.limit]}, indent=2, default=str))
                return 0
            if not args.content_id or len(rows) != 1 or args.snapshot is None:
                parser.error("fetch requires one canonical --content-id and an output --snapshot")
            if args.snapshot.exists():
                raise SnapshotError("Snapshot output exists; choose a new path instead of overwriting a reviewed artifact")
            result = collect(rows[0], region, token=os.getenv("TMDB_READ_ACCESS_TOKEN"), network=args.network, offline=args.offline)
            args.snapshot.parent.mkdir(parents=True, exist_ok=True)
            args.snapshot.write_text(json.dumps(result, indent=2) + "\n")
            print(f"Saved {result['outcome']} receipt; database_writes=false. Validate with preview before approval.")
            return 0 if result["outcome"] == "response" else 2
        if not args.snapshot or not args.review:
            parser.error("preview/apply require --snapshot and --review")
        item = json.loads(args.snapshot.read_text())
        identity(item)
        if ((args.region and args.region != item["region_code"])
                or (args.content_id and args.content_id != item["content_id"])):
            raise SnapshotError("Explicit content/region flags conflict with the saved snapshot")
        if args.command == "preview":
            if args.review.exists():
                raise SnapshotError("Review output exists; choose a new path")
            result = reconcile(url, item)
            document = {k: v for k, v in result.items() if k not in {"execution", "database_writes", "approval_sha256"}}
            args.review.parent.mkdir(parents=True, exist_ok=True)
            args.review.write_text(json.dumps(document, indent=2) + "\n")
            print(json.dumps(result, indent=2, default=str))
        else:
            result = reconcile(url, item, apply=True, approved=json.loads(args.review.read_text()),
                               approval_sha256=args.approval_sha256, confirmation=args.confirm_database)
            print(json.dumps(result, indent=2, default=str))
        return 0
    except SnapshotError as exc:
        print(str(exc), file=sys.stderr)
    except (SQLAlchemyError, OSError, ValueError, RuntimeError):
        print("Availability operation failed; no partial regional transaction was committed. Check local configuration/schema/artifacts.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
