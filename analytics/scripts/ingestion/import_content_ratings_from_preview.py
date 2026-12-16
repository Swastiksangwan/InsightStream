#!/usr/bin/env python3
"""Review and apply only TMDb rating pairs from original details + collection sidecars."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import psycopg2
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from analytics.scripts.common.paths import REPO_ROOT, ensure_backend_import_path
from analytics.scripts.ingestion import fetch_tmdb_sample as tmdb

ensure_backend_import_path()
from scripts.database_snapshot import digest
from scripts.migration_database import target_url, verify_target
from scripts.migration_management import verify_development_backup

DATABASE = "insightstream_db"
CHANGES = {"insert", "rating_and_votes", "rating_only", "votes_only", "freshness_only"}


class RatingsImportError(RuntimeError):
    pass


def unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Ambiguous JSON")
    return obj


def catalog(conn, ids):
    # Read a single ordered snapshot, including the independent content.tmdb_id.
    rows = conn.execute(text("""
        SELECT c.id AS content_id,c.content_type,c.title,c.year,c.tmdb_id,
               t.external_id AS external_tmdb,i.external_id AS imdb_id
        FROM public.content c
        LEFT JOIN public.external_ids t ON t.content_id=c.id AND t.source_name='tmdb'
        LEFT JOIN public.external_ids i ON i.content_id=c.id AND i.source_name='imdb'
        ORDER BY c.id
    """)).mappings().all()
    if not rows or any(len({r[k] for r in rows}) != len(rows)
                       for k in ("content_id", "tmdb_id", "external_tmdb", "imdb_id")):
        raise RatingsImportError("Empty catalog or duplicate identities.")
    if ids and (len(set(ids)) != len(ids) or set(ids) - {r["content_id"] for r in rows}):
        raise RatingsImportError("Duplicate or unknown content IDs.")
    return [dict(r) for r in rows if not ids or r["content_id"] in ids]


def identity(item):
    media = tmdb.CONTENT_TYPE_TO_MEDIA_TYPE.get(item["content_type"])
    tid = item["tmdb_id"]
    if (not media or type(tid) is not int or tid < 1 or str(tid) != item["external_tmdb"]
            or not re.fullmatch(r"tt[0-9]{7,}", item["imdb_id"] or "")):
        raise RatingsImportError("Inconsistent catalog identity.")
    return f"/{media}/{tid}", f"{media}_{tid}_details.json"


def valid_pair(score, votes):
    return (tmdb.valid_rating_pair(score, votes)
            and Decimal(str(score)) * 1000 == int(Decimal(str(score)) * 1000))


def inspect_evidence(item, directory, evidence):
    """An old sidecar can describe a difference without proving the file's bytes."""
    try:
        endpoint, filename = identity(item)
    except RatingsImportError:
        return "identity_conflict"
    raw_path = directory / filename
    raw = raw_path.read_bytes()
    evidence.update(file=filename, sha256=hashlib.sha256(raw).hexdigest())
    data = json.loads(raw, object_pairs_hook=unique_keys)
    if not isinstance(data, dict):
        return "invalid_evidence"
    movie = item["content_type"] == "movie"
    title, released, wrong = (("title", "release_date", "first_air_date") if movie
                              else ("name", "first_air_date", "release_date"))
    ids = data.get("external_ids", {})
    if (type(data.get("id")) is not int or data["id"] != item["tmdb_id"]
            or data.get("media_type", "movie" if movie else "tv") != ("movie" if movie else "tv")
            or wrong in data or not isinstance(data.get(title), str) or not data[title].strip()
            or data[title].strip().casefold() != item["title"].strip().casefold()
            or not isinstance(ids, dict) or ids.get("imdb_id") not in (None, item["imdb_id"])
            or date.fromisoformat(data[released]).year != item["year"]
            or (movie and data.get("imdb_id") != item["imdb_id"])
            or data.get("imdb_id") not in (None, item["imdb_id"])):
        return "identity_conflict"
    score, votes = data.get("vote_average"), data.get("vote_count")
    if not valid_pair(score, votes):
        return "invalid_pair"
    evidence.update(score=score, votes=votes)
    sidecar = tmdb.cache_metadata_path(raw_path).read_bytes()
    evidence["sidecar_sha256"] = hashlib.sha256(sidecar).hexdigest()
    meta = json.loads(sidecar, object_pairs_hook=unique_keys)
    if not isinstance(meta, dict):
        return "invalid_evidence"
    params = meta.get("request_parameters")
    if (meta.get("source") != "tmdb" or meta.get("response_status") != 200
            or meta.get("request_path") != endpoint or not isinstance(params, dict)
            or set(params) - {"language", "append_to_response", "include_video_language"}
            or meta.get("request_signature") != tmdb.build_request_signature(endpoint, params)):
        return "invalid_receipt"
    stamp = tmdb.normalize_aware_iso_timestamp(meta.get("fetched_at"))
    if not stamp or datetime.fromisoformat(stamp) > datetime.now(timezone.utc):
        return "invalid_timestamp"
    evidence.update(collected_at=stamp, request_path=endpoint,
                    request_signature=meta["request_signature"])
    if "response_sha256" not in meta:
        return "unbound_legacy"
    if meta["response_sha256"] != evidence["sha256"]:
        return "checksum_conflict"
    return "verified"


def classify(current, ev):
    if ev["status"] != "verified":
        return ev["status"]
    if current is None:
        return "insert"
    stamp = datetime.fromisoformat(ev["collected_at"]).replace(tzinfo=None)
    payload = current["source_payload"]
    if (current["raw_score_scale"] != 10 or not current["fetched_at"]
            or not valid_pair(current["raw_score"], current["vote_count"])
            or current["normalized_score"] != current["raw_score"] * 10
            or (payload is not None and (
                not isinstance(payload, dict)
                or not valid_pair(payload.get("vote_average"), payload.get("vote_count"))
                or Decimal(str(payload["vote_average"])) != current["raw_score"]
                or payload["vote_count"] != current["vote_count"]))):
        return "stored_conflict"
    # Legacy payloads only recorded the pair. A receipt-bearing row must still
    # describe this title and the same source time even when its pair matches.
    if payload and {"request_path", "collected_at", "response_sha256", "request_signature"} & payload.keys():
        if (payload.get("request_path") != ev["request_path"]
                or tmdb.normalize_aware_iso_timestamp(payload.get("collected_at"))
                != current["fetched_at"].replace(tzinfo=timezone.utc).isoformat()
                or any(not isinstance(payload.get(field), str)
                       or not re.fullmatch("[a-f0-9]{64}", payload[field])
                       for field in ("response_sha256", "request_signature"))):
            return "stored_conflict"
    if stamp < current["fetched_at"]:
        return "stale"
    score_changed = current["raw_score"] != Decimal(str(ev["score"]))
    votes_changed = current["vote_count"] != ev["votes"]
    if stamp == current["fetched_at"]:
        if (score_changed or votes_changed
                or (payload or {}).get("response_sha256", ev["sha256"]) != ev["sha256"]):
            return "timestamp_conflict"
        return "unchanged"
    if score_changed:
        return "rating_and_votes" if votes_changed else "rating_only"
    return "votes_only" if votes_changed else "freshness_only"


def plan(conn, directory, ids=()):
    source = conn.execute(text("""
        SELECT id, source_name, raw_score_scale_default, weight, is_active
        FROM public.rating_sources WHERE source_name='tmdb'
    """)).mappings().one()
    if source["raw_score_scale_default"] != 10 or not source["is_active"] or source["weight"] != 1:
        raise RatingsImportError("Unexpected TMDb registry. No registry changes are allowed.")
    items = catalog(conn, ids)
    current = {}
    for row in conn.execute(text("""
        SELECT content_id,id,raw_score,raw_score_scale,normalized_score,vote_count,
               rating_count_label,rating_url,source_payload,fetched_at,updated_at
        FROM public.content_ratings WHERE rating_source_id=:sid
    """), {"sid": source["id"]}).mappings():
        if row["content_id"] in current:
            raise RatingsImportError("Duplicate stored TMDb rating.")
        current[row["content_id"]] = dict(row)
    for item in items:
        ev = {}
        try:
            ev["status"] = inspect_evidence(item, directory, ev)
        except FileNotFoundError:
            ev["status"] = "missing_evidence"
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            ev["status"] = "invalid_evidence"
        old = current.get(item["content_id"])
        action = classify(old, ev)
        flags = []
        if old and "score" in ev and valid_pair(old["raw_score"], old["vote_count"]):
            if abs(Decimal(str(ev["score"])) - old["raw_score"]) >= Decimal("0.3"):
                flags.append("rating_shift")
            if ev["votes"] < old["vote_count"]:
                flags.append("vote_decrease")
        item.update(existing=old, evidence=ev, action=action, flags=flags)
    # Bind score projections to the other sources without copying their datasets.
    context = conn.execute(text("""
        SELECT s.source_name, s.weight, s.is_active, r.content_id, r.normalized_score, r.vote_count
        FROM public.rating_sources s LEFT JOIN public.content_ratings r
          ON r.rating_source_id=s.id AND r.content_id=ANY(:scope)
        WHERE s.source_name <> 'tmdb' ORDER BY s.id,r.content_id
    """), dict(scope=[i["content_id"] for i in items])).mappings()
    result = dict(score_context_sha256=digest([dict(r) for r in context]),
                  format="tmdb-ratings-v1", database=conn.execute(text("SELECT current_database()")).scalar_one(),
                  source=dict(source), rows=items, counts=dict(Counter(i["action"] for i in items)))
    return json.loads(json.dumps(result, default=str))


def write_pair(conn, item, sid):
    ev = item["evidence"]
    params = dict(cid=item["content_id"], sid=sid, score=ev["score"], votes=ev["votes"],
                  label=tmdb.format_rating_count_label(ev["votes"]),
                  stamp=datetime.fromisoformat(ev["collected_at"]).replace(tzinfo=None),
                  payload=json.dumps(dict(vote_average=ev["score"], vote_count=ev["votes"],
                                          response_sha256=ev["sha256"], request_path=ev["request_path"],
                                          request_signature=ev["request_signature"],
                                          collected_at=ev["collected_at"])))
    if item["action"] == "insert":
        sql = """INSERT INTO public.content_ratings
                 (content_id,rating_source_id,raw_score,raw_score_scale,normalized_score,
                  vote_count,rating_count_label,source_payload,fetched_at)
                 VALUES (:cid,:sid,:score,10,:score*10,:votes,:label,CAST(:payload AS jsonb),:stamp)"""
    else:
        params["id"] = item["existing"]["id"]
        sql = """UPDATE public.content_ratings SET raw_score=:score, normalized_score=:score*10,
                 vote_count=:votes,rating_count_label=:label,source_payload=CAST(:payload AS jsonb),
                 fetched_at=:stamp,updated_at=CURRENT_TIMESTAMP
                 WHERE id=:id AND content_id=:cid AND rating_source_id=:sid AND fetched_at<:stamp"""
    if conn.execute(text(sql), params).rowcount != 1:
        raise RatingsImportError("TMDb row changed. Roll back and review again.")


def apply_review(conn, directory, ids, approved, approval_hash, acknowledge=False):
    conn.execute(text("SET LOCAL lock_timeout='3s'"))
    conn.execute(text("LOCK TABLE public.content, public.external_ids, public.rating_sources IN SHARE MODE"))
    conn.execute(text("LOCK TABLE public.content_ratings IN SHARE ROW EXCLUSIVE MODE"))
    report = plan(conn, directory, ids)
    if report != approved or digest(report) != approval_hash:
        raise RatingsImportError("Review changed. Recheck source evidence and database.")
    changes = [r for r in report["rows"] if r["action"] in CHANGES]
    if set(report["counts"]) - CHANGES - {"unchanged", "unbound_legacy", "stale"}:
        raise RatingsImportError("Resolve invalid or conflicting evidence or select a narrower scope.")
    if not acknowledge and any(r["flags"] for r in changes):
        raise RatingsImportError("Review vote decreases and large movements first.")
    for item in changes:
        write_pair(conn, item, report["source"]["id"])
    if changes:
        after = plan(conn, directory, ids)
        for old, new in zip(report["rows"], after["rows"]):
            if old["action"] in CHANGES:
                if (new["action"] != "unchanged" or new["evidence"] != old["evidence"]
                        or new["existing"]["source_payload"].get("response_sha256") != old["evidence"]["sha256"]):
                    raise RatingsImportError("TMDb verification failed. Rolling back.")
            elif new != old:
                raise RatingsImportError("Excluded record or evidence changed. Rolling back.")
    return report


def decode_details(response):
    if response.status_code != 200:
        raise ValueError("Expected HTTP 200")
    return response.json(object_pairs_hook=unique_keys)


def collect(items, directory):
    """Explicit small online preview. Never replace the catalog cache."""
    from dotenv import dotenv_values

    token = os.getenv(tmdb.TOKEN_ENV_VAR) or dotenv_values(REPO_ROOT / "backend/.env").get(tmdb.TOKEN_ENV_VAR)
    if not token or not 1 <= len(items) <= 5 or REPO_ROOT in directory.parents:
        raise RatingsImportError("Collection requires a token, 1–5 IDs and a new private directory outside Git.")
    targets = [identity(item) for item in items]
    directory.mkdir(mode=0o700)
    failures = 0
    for endpoint, filename in targets:
        retries = []

        def pause(delay):
            retries.append(delay)
            time.sleep(delay)

        params = {"language": "en-US"}
        try:
            data = tmdb.fetch_tmdb_json(endpoint, token, params, tmdb.RequestPolicy(max_retries=1),
                                        sleep_fn=pause, response_decoder=decode_details)
        except tmdb.TmdbFetchError as exc:
            failures += 1
            print(json.dumps(dict(endpoint=endpoint, error=exc.failure_class, retries=len(retries))))
            if exc.status_code in (401, 403, 429):
                break
            continue
        timestamp = datetime.now(timezone.utc).isoformat()
        path = directory / filename
        tmdb.save_json(path, data)
        tmdb.save_cache_metadata(path, endpoint, params, tmdb.build_request_signature(endpoint, params), timestamp)
        print(json.dumps(dict(endpoint=endpoint, collected_at=timestamp, retries=len(retries))))
    if failures:
        raise RatingsImportError("Incomplete collection. Preserve this directory and inspect failures before retrying.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, default=tmdb.RAW_OUTPUT_DIR)
    parser.add_argument("--content-id", type=int, action="append", default=[])
    parser.add_argument("--review", type=Path, help="New private review on preview, approved file on apply.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--collect", action="store_true", help="Fetch only specified title details, then preview.")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-database")
    parser.add_argument("--approval-sha256")
    parser.add_argument("--backup-manifest", type=Path)
    parser.add_argument("--acknowledge-outliers", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o077)
    try:
        directory = args.cache_dir.expanduser().resolve()
        review = args.review.expanduser().resolve() if args.review else None
        if review and (REPO_ROOT in review.parents or (not args.apply and review.exists())):
            raise RatingsImportError("Use a private review outside the repository. Never overwrite a preview.")
        if args.apply:
            if not (review and args.approval_sha256 and args.backup_manifest
                    and args.confirm_database == DATABASE and not review.stat().st_mode & 0o077):
                raise RatingsImportError("Apply requires a private review, digest, backup and explicit database.")
            approved = json.loads(review.read_bytes(), object_pairs_hook=unique_keys)
            verify_development_backup(args.backup_manifest)
        engine = create_engine(target_url(DATABASE))
        if args.collect:
            if not args.content_id or not review:
                raise RatingsImportError("Specify explicit IDs and a new private review for collection.")
            with engine.begin() as conn:
                conn.execute(text("SET TRANSACTION READ ONLY"))
                verify_target(conn.connection.driver_connection, DATABASE)
                items = catalog(conn, args.content_id)
            collect(items, directory)
        with engine.begin() as conn:
            if not args.apply:
                conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            conn.execute(text("SET LOCAL search_path=pg_catalog,public"))
            conn.execute(text("SET LOCAL timezone='UTC'"))
            verify_target(conn.connection.driver_connection, DATABASE, write=args.apply)
            if args.apply:
                report = apply_review(conn, directory, args.content_id, approved, args.approval_sha256,
                                      args.acknowledge_outliers)
            else:
                report = plan(conn, directory, args.content_id)
                if review:
                    with review.open("x", encoding="utf-8") as f:
                        json.dump(report, f, indent=2, ensure_ascii=False)
        print(json.dumps(dict(mode="apply" if args.apply else "preview", counts=report["counts"],
                              approval_sha256=digest(report),
                              flagged_ids=[r["content_id"] for r in report["rows"] if r["flags"]])))
        return 0
    except RatingsImportError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, RuntimeError, SQLAlchemyError, psycopg2.Error, KeyError, TypeError):
        print("TMDb operation refused. Check private files, source, target and backup.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
