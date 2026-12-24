"""Bounded offline replay. Preview by default, never collect or open a shared cache."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from zoneinfo import ZoneInfo

from sqlalchemy import create_engine, text

from analytics.scripts.common.paths import ensure_backend_import_path
from analytics.scripts.ingestion import import_content_metadata_from_preview as metadata
from analytics.scripts.ingestion import import_content_videos_from_preview as videos
from analytics.scripts.providers.tmdb import tmdb_video_metadata
from analytics.scripts.refresh import content_refresh_executor as executor
from analytics.scripts.refresh import isolated_evidence as evidence
from analytics.scripts.refresh import series_refresh_state as series
from analytics.scripts.refresh.isolated_evidence import Refused, canonical, require

ensure_backend_import_path()
from scripts import database_snapshot, migration_schema
from scripts.database_snapshot import digest
from scripts import migration_database as database, migration_management as migrations


DEVELOPMENT = "insightstream_db"
CALENDAR = ZoneInfo("Asia/Kolkata")
READ_ONLY = r"-c default_transaction_read_only=on -c default_transaction_isolation=repeatable\ read"


def implementation():
    modules = (evidence, evidence.tm, executor, series, metadata, videos, tmdb_video_metadata,
               database, migrations, database_snapshot, migration_schema)
    paths = [Path(__file__), *(Path(module.__file__) for module in modules)]
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in paths}


def row(conn, sql, cid):
    record = conn.execute(text(sql), {"id": cid}).mappings().one_or_none()
    result = dict(record or {})
    for key in ("last_error", "last_fetch_error"):
        if result.get(key):
            result[key] = digest(result[key])
    return result


def needs_state(state, source, changed, status):
    if not state:
        return True
    is_series = "last_status" in state
    previous = state.get("last_successful_at" if is_series else "last_fetched_at")
    last_source = state.get("last_source_fetched_at")
    require(all(t is None or t <= source.collected for t in (previous, last_source)),
            "older source")
    if previous == source.collected:
        consistent = (state["last_status"] == status and state["last_request_signature"] == source.signature
                      and last_source == previous) if is_series else (
            state["last_fetch_status"] == status and state["source_snapshot_empty"] == (status == "empty"))
        require(consistent and not changed and not state["consecutive_failure_count"],
                "conflicting equal-time snapshot")
        return False
    require(state["last_attempted_at"] <= source.attempted, "newer attempt would be lost")
    return True


def lifecycle(source, core, prior, day):
    preview = executor.build_series_preview_item(source.item, source.details, as_of=day)
    stats = metadata.ImportStats("DRY RUN", "isolated")
    record = metadata.preview_record_from_item(preview, 1, stats)
    require(record and record.series_metadata, "invalid lifecycle preview")
    updates = metadata.content_update_plan(core, record, stats)
    allowed = {k: v for k, v in updates.items() if k in {"status", "latest_activity_date"}}
    fields = {k: record.series_metadata[k] for k in metadata.SERIES_METADATA_FIELDS
              if not metadata.values_equal(prior[k], record.series_metadata[k])}
    return {"core": allowed, "series": fields}


def series_plan(conn, source, core, today):
    cid = core["id"]
    details = source.details
    executor.validate_series_details(details)
    require(details["last_air_date"] is None or evidence.tm.parse_date_string(details["last_air_date"]),
            "invalid last air date")
    require(isinstance(details["type"], str) and details["type"].strip(), "missing series type")
    numbers = [s["season_number"] for s in details["seasons"]]
    require(len(numbers) == len(set(numbers)) and min(numbers, default=0) >= 0
            and sorted(n for n in numbers if n) == list(range(1, details["number_of_seasons"] + 1)),
            "incomplete season list")
    episodes = [details["last_episode_to_air"], details["next_episode_to_air"]]
    require(all(e is None or e.get("show_id", details["id"]) == details["id"] for e in episodes),
            "episode identity mismatch")
    for item in [*details["seasons"], *episodes]:
        if item is not None:
            require(item["air_date"] is None or evidence.tm.parse_date_string(item["air_date"]),
                    "invalid air date")
    prior = row(conn, "SELECT * FROM public.content_series_metadata WHERE content_id=:id", cid)
    require(prior, "expected existing series metadata")
    require(prior["source_name"] in ("tmdb", None), "unmanaged series metadata")
    state = row(conn, "SELECT * FROM public.content_series_fetch_state WHERE content_id=:id", cid)
    if not state.get("last_successful_at") and prior["last_refreshed_at"]:
        require(prior["last_refreshed_at"].replace(tzinfo=CALENDAR) < source.collected,
                "older than legacy metadata")
    day = source.collected.astimezone(CALENDAR).date()
    historical = lifecycle(source, core, prior, day)
    changes = lifecycle(source, core, prior, today)
    changed = any(changes.values())
    pending = needs_state(state, source, changed, "success")
    proof = series.provenance(source.provenance)
    regressions = [k for k, v in changes["series"].items()
                   if k in ("number_of_seasons", "number_of_episodes", "released_seasons_count",
                            "next_season_number", "last_air_date", "last_episode_air_date")
                   and v is not None and prior[k] is not None and (v < prior[k] if isinstance(v, int) else str(v) < str(prior[k]))]
    if "latest_activity_date" in changes["core"] and core["latest_activity_date"] and (
            str(changes["core"]["latest_activity_date"]) < str(core["latest_activity_date"])):
        regressions.append("latest_activity_date")
    report = dict(prior=prior, state=state, historical_day=day, historical=historical,
                  changes=changes, calendar_drift=historical != changes,
                  clearings=[k for k, v in changes["series"].items() if v is None],
                  regressions=regressions, pending=pending,
                  bookkeeping=dict(success=proof, attempted_at=source.attempted,
                                   advance_last_change=changed) if pending else None)

    def write():
        if changes["core"]:
            metadata.update_content_fields(conn, cid, changes["core"])
        if changes["series"]:
            metadata.update_series_metadata(conn, cid, changes["series"])
        series.record_success(conn, cid, proof, changed=changed, attempted_at=source.attempted)

    return report, write


def video_plan(conn, source, core):
    cid = core["id"]
    raw = source.details["videos"]
    require(set(raw) == {"results"} and isinstance(raw["results"], list), "partial video container")
    for video in raw["results"]:
        require(video["iso_639_1"] in source.languages or video["iso_639_1"] is None,
                "unexpected video language")
        require(type(video["official"]) is bool and type(video["size"]) is int and video["size"] >= 0
                and all(isinstance(video[k], str) and video[k].strip()
                        for k in ("site", "key", "name", "type", "iso_3166_1", "published_at")),
                "partial video record")
        evidence.timestamp(video["published_at"])
    preview = executor.build_video_preview_item(source.item, source.details, source.provenance,
                                               detail_language="en-US", requested_languages=source.languages)
    desired, _, safe = videos.normalize_preview_videos(preview, "en")
    complete, _ = videos.validate_snapshot_metadata(preview, len(desired))
    status = preview["videos_fetch_status"]
    require(safe and complete and preview["videos_snapshot_complete"] and preview["videos_stale_cleanup_safe"]
            and status == ("success" if desired else "empty") and len(desired) == len(raw["results"]),
            "incomplete or lossy video snapshot")
    existing, primary, has_primary = videos.load_existing_state(conn, cid)
    times = {r.id: (r.created_at, r.updated_at) for r in conn.execute(text(
        "SELECT id, created_at, updated_at FROM public.content_videos WHERE content_id=:id AND source='tmdb'"
    ), {"id": cid})}
    for video in existing:
        video["created_at"], video["updated_at"] = times[video["id"]]
    require(not has_primary or primary in {videos.video_identity(r) for r in existing}, "unmanaged primary")
    require(all((r["language_code"] or "null") in source.languages for r in existing),
            "stored language outside snapshot")
    existing.sort(key=videos.video_identity)
    plan = videos.build_video_plan(existing, desired, primary, stale_cleanup_safe=True,
                                   preferred_language="en", current_primary_exists=has_primary)
    state = row(conn, """SELECT * FROM public.content_video_fetch_state
                         WHERE content_id=:id AND source='tmdb'""", cid)
    require(not (existing or has_primary) or state.get("last_fetched_at") is not None,
            f"Content {cid} needs a verified video collection time. Reconcile its source history first.")
    changed = bool(plan.inserts or plan.updates or plan.stale_ids or plan.primary_changed)
    pending = needs_state(state, source, changed, status)
    action = "unchanged"
    if plan.primary_changed:
        action = "create" if not primary else ("replace" if plan.selected_identity else "remove")
    before = {videos.video_identity(r): r for r in existing}
    after = {videos.video_identity(r): r for r in desired}
    diff = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        fields = [f for f in videos.VIDEO_COMPARE_FIELDS if old and new
                  and videos.comparable_value(old[f]) != videos.comparable_value(new[f])]
        change = "added" if not old else "removed" if not new else "updated" if fields else "unchanged"
        diff.append(dict(identity=key, action=change, stored=old, proposed=new, fields=fields,
                         clearings=[f for f in fields if new[f] is None]))
    report = dict(rows=diff, primary_before=primary, primary_after=plan.selected_identity,
                  primary_action=action, state=state, pending=pending,
                  primary_row=row(conn, "SELECT * FROM public.content_primary_videos WHERE content_id=:id", cid),
                  bookkeeping=dict(status=status, attempted_at=source.attempted,
                                   last_fetched_at=source.collected) if pending else None)

    def write():
        if changed:
            videos.apply_video_snapshot(conn, cid, plan)
        require(videos.update_fetch_state(conn, cid, status, None, source.attempted, source.collected),
                "video state not recorded")

    return report, write


def prepare(conn, args):
    return prepare_sources(conn, args, evidence.load(args))


def prepare_sources(conn, args, sources, *, as_of=None):
    """Reuse one already validated five-title capture set for planning and readback."""
    require(1 <= len(sources) <= 5, "expected one to five explicit targets")
    today = as_of or datetime.now(CALENDAR).date()
    targets, writes = [], []
    for source in sources:
        item = source.item
        cid = item["content_id"]
        core = row(conn, """SELECT c.*, e.external_id, e.source_name FROM public.content c JOIN public.external_ids e
                            ON e.content_id=c.id AND lower(e.source_name)='tmdb' WHERE c.id=:id""", cid)
        date_key = "first_air_date" if item["content_type"] == "series" else "release_date"
        require(core and core["source_name"] == "tmdb" and str(core["tmdb_id"]) == item["tmdb_id"] == core["external_id"]
                and all(core[k] == item[k] for k in ("title", "content_type", "original_language"))
                and str(core["release_date"]) == source.details[date_key], "canonical target mismatch")
        target = dict(content_id=cid, core=core, scopes=item["refresh_scopes"], hashes=source.hashes,
                      collected=source.collected, signature=source.signature, attempted=source.attempted,
                      languages=source.languages, prior_languages=source.prior_languages,
                      scope_changed=set(source.prior_languages) != set(source.languages))
        for domain in item["refresh_scopes"]:
            report, write = (series_plan(conn, source, core, today) if domain == "series_metadata"
                             else video_plan(conn, source, core))
            target[domain] = report
            if report["pending"]:
                writes.append(write)
        targets.append(target)
    review = dict(database=args.database, implementation=implementation(), calendar=CALENDAR.key,
                  manifest_sha256=args.manifest_sha256, targets=targets, pending_domains=len(writes))
    return dict(review=review, approval_sha256=digest(review), execution_day=today), writes


def approval(args):
    require(args.confirm_database == args.database and args.approval_sha256 and args.review
            and (args.database != DEVELOPMENT or args.backup_manifest), "missing application gate")
    evidence.private_directory(args.review.parent)
    require(args.source not in args.review.parents and not args.review.lstat().st_mode & 0o077,
            "review must be private and separate from source")
    saved = evidence.strict_json(evidence.read_member(args.review.parent, args.review.name))
    require(saved["approval_sha256"] == args.approval_sha256 == digest(saved["review"]),
            "review digest mismatch")
    return saved["review"]


def verify_bookkeeping(approved, actual, applied_at):
    """Compare typed, digest-checked expectations with the in-transaction readback."""
    require(len(approved["targets"]) == len(actual["targets"]), "bookkeeping target count mismatch")
    for target, readback in zip(approved["targets"], actual["targets"]):
        cid = target["content_id"]
        require(cid == readback["content_id"], "bookkeeping target mismatch")
        for domain in target["scopes"]:
            plan = target[domain]
            if not plan["pending"]:
                continue
            book = plan["bookkeeping"]
            state = readback[domain]["state"]
            expected = dict(last_attempted_at=book["attempted_at"], consecutive_failure_count=0)
            if domain == "videos":
                expected.update(last_fetched_at=book["last_fetched_at"], last_fetch_status=book["status"],
                                source_snapshot_empty=book["status"] == "empty", last_fetch_error=None,
                                last_fetch_retryable=False, last_failure_class=None, updated_at=applied_at)
            else:
                proof = book["success"]
                changed = book["advance_last_change"]
                prior = plan["state"]
                expected.update(
                    last_status="success", last_error=None, retryable=False, failure_class=None,
                    last_successful_at=proof["collected"], last_source_fetched_at=proof["collected"],
                    last_request_signature=proof["signature"], last_source_origin=proof["origin"],
                    last_applied_at=applied_at,
                    last_changed_at=applied_at if changed else prior.get("last_changed_at"),
                    change_source_at=proof["collected"] if changed else prior.get("change_source_at"),
                )
            for field, value in expected.items():
                if isinstance(state.get(field), datetime) and isinstance(value, str):
                    value = datetime.fromisoformat(value)
                require(field in state and state[field] == value,
                        f"Content {cid} {domain} bookkeeping mismatch in {field}")


def apply_batch(conn, args):
    expected = approval(args)
    require(args.apply and conn.in_transaction() and not conn.connection.driver_connection.autocommit
            and conn.get_isolation_level() == "READ COMMITTED", "unsupported apply transaction")
    raw = conn.connection.driver_connection
    if args.database != DEVELOPMENT:
        require(database.verify_test_connection(raw)["database"] == args.database, "unknown fixture target")
    database.verify_target(raw, args.database, write=True)
    conn.execute(text("SET LOCAL lock_timeout='3s'"))
    conn.execute(text("""LOCK TABLE public.content, public.external_ids, public.content_series_metadata,
                      public.content_videos, public.content_primary_videos, public.content_video_fetch_state,
                      public.content_series_fetch_state IN SHARE ROW EXCLUSIVE MODE"""))
    if args.database == DEVELOPMENT:
        status = migrations.inspect(conn.connection.driver_connection, DEVELOPMENT)
        require(status["baseline_registered"] and not status["pending"], "schema drift")
        migrations.verify_development_backup(args.backup_manifest)
    result, writes = prepare(conn, args)
    require(result["approval_sha256"] == args.approval_sha256
            and canonical(result["review"]) == canonical(expected), "stale approval")
    require(not any(t.get("series_metadata", {}).get("calendar_drift") for t in expected["targets"]),
            "calendar drift requires separate review")
    for write in writes:
        write()
    check, remaining = prepare(conn, args)
    require(not remaining and check["review"]["implementation"] == expected["implementation"],
            "failed convergence")
    verify_bookkeeping(result["review"], check["review"], conn.scalar(text("SELECT transaction_timestamp()")))
    return len(writes)


def preview(conn, args):
    evidence.private_directory(args.output.parent)
    require(args.source not in args.output.parents, "output must be outside source")
    result, _ = prepare(conn, args)
    with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(result, stream, default=str, sort_keys=True, indent=2, allow_nan=False)
    return result["approval_sha256"]


def run(args):
    require(args.database == DEVELOPMENT, "unsupported database")
    if args.apply:
        require(not args.output, "apply takes an existing review")
        approval(args)
    else:
        require(args.output and not any((args.review, args.approval_sha256, args.backup_manifest,
                                         args.confirm_database)), "preview requires only new output")
    url = database.target_url(args.database)
    database.verify_url(url, args.database)
    options = "-c default_transaction_isolation=read\\ committed" if args.apply else READ_ONLY
    engine = create_engine(url, connect_args={"options": options})
    try:
        with engine.connect() as conn:
            with conn.begin():
                raw = conn.connection.driver_connection
                database.verify_target(raw, args.database, write=args.apply)
                conn.execute(text("SET LOCAL search_path=pg_catalog,public"))
                conn.execute(text("SET LOCAL timezone='Asia/Kolkata'"))
                if args.apply:
                    count = apply_batch(conn, args)
                else:
                    require(conn.scalar(text("SHOW transaction_read_only")) == "on"
                            and conn.get_isolation_level() == "REPEATABLE READ", "unsafe preview connection")
                    status = migrations.inspect(raw, args.database)
                    require(status["baseline_registered"] and not status["pending"], "schema drift")
                    value = preview(conn, args)
                    conn.rollback()
                    return value
        return f"Committed {count} domains"
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--target", action="append", required=True, metavar="ID:DOMAINS")
    parser.add_argument("--database", required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-database")
    parser.add_argument("--review", type=Path)
    parser.add_argument("--approval-sha256")
    parser.add_argument("--backup-manifest", type=Path)
    args = parser.parse_args()
    try:
        print(run(args))
    except Exception as error:
        reason = str(error) if isinstance(error, Refused) else type(error).__name__
        print(f"Replay stopped ({reason}). Inspect state before any retry.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
