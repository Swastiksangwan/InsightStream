"""One reviewed combined wave. Read-only verification unless explicitly applying."""
from __future__ import annotations

import argparse
import fcntl
import os
import sys
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

from psycopg2 import sql
from sqlalchemy import create_engine, text

from analytics.scripts.refresh import isolated_evidence as ev
from analytics.scripts.refresh import refresh_batch_plan as plans, refresh_batch_review as batch
from analytics.scripts.refresh import replay_content_refresh as replay
from analytics.scripts.refresh.isolated_evidence import Refused, canonical, require
from scripts import database_snapshot as snapshots, migration_database as database, migration_management as migrations

WAVE = "combined"


def read(root, name):
    return ev.strict_json(ev.read_member(root, name))


def checked_review(args, plan):
    """Bind the human report and the exact application population to an independent pin."""
    ev.private_directory(args.review)
    index = read(args.review, "index.json")
    require(batch.digest(index) == args.approval_sha256, "wave approval digest mismatch")
    require(batch.digest(plan) == args.plan_sha256 == index["plan_sha256"]
            and plan["database"] == index["database"] == args.database
            and index["synthetic"] is (args.database != replay.DEVELOPMENT)
            and index["implementation"] == plan["code"] == plans.implementation(), "changed plan or implementation")
    require(index["wave"] == WAVE and batch.wave_ready(plan, WAVE, args.database)
            and index["ready_for_approval"] is True and index["exclusions"] == plan["blocked"],
            "only a complete bounded combined wave is supported")
    require(ev.read_member(args.review, "summary.md") == batch.summary(index), "changed human review")
    groups = plan["waves"][WAVE]
    require(len(index["groups"]) == len(groups), "partial or extra group")
    targets = [t for g in groups for t in g["targets"]]
    directory, spent = batch.journal(args.root, WAVE, args.plan_sha256, targets)
    require(len(spent) == len(targets), "incomplete collection")
    expected = {"summary.md", "index.json"}
    bundles = []
    for n, (group, record) in enumerate(zip(groups, index["groups"]), 1):
        name = f"combined-{n:03}"
        expected.update((name, name + ".json"))
        require(group["group"] == record["group"] == name and record["group_sha256"] == batch.digest(group)
                and record["status"] == "reviewable", "blocked or reordered group")
        items = group["targets"]
        entries = record["targets"]
        require(len(entries) == len(items), "incomplete group")
        group_args = SimpleNamespace(database=args.database, source=args.review / name,
                                     manifest="SHA256SUMS", manifest_sha256=record["manifest_sha256"],
                                     target=[f"{batch.identity(t)}:series_metadata,videos" for t in items])
        sources = ev.load(group_args)
        by_id = {s.item["content_id"]: s for s in sources}
        report = read(args.review, name + ".json")
        prior = report["review"]
        require(report["approval_sha256"] == record["review_sha256"] == batch.digest(prior)
                and prior["calendar"] == replay.CALENDAR.key
                and prior["manifest_sha256"] == group_args.manifest_sha256
                and prior["database"] == args.database and prior["implementation"] == replay.implementation()
                and prior["pending_domains"] == len(items)*2
                and [t["content_id"] for t in prior["targets"]] == sorted(by_id), "changed group review")
        reviewed = {t["content_id"]: t for t in prior["targets"]}
        for target, entry in zip(items, entries):
            cid = batch.identity(target)
            source = by_id[cid]
            reason, capture = batch.saved(directory / str(cid), target)
            require(not reason and source.item == target["item"] and source.prior_languages == target["prior_languages"]
                    and source.hashes == {k: sha256(b).hexdigest() for k, b in
                                          zip(("request", "body", "cache", "receipt"), capture[2:])}
                    and source.hashes == reviewed[cid]["hashes"], "capture mismatch")
            delta = reviewed[cid]
            require(not delta["series_metadata"]["calendar_drift"]
                    and all(delta[k]["pending"] for k in source.item["refresh_scopes"]),
                    "calendar drift or partially applied work")
            expected_entry = dict(content_id=cid, item=source.item, planner_selected=True,
                                  application_eligible=True, status="reviewable", request=target["params"],
                                  prior_languages=target["prior_languages"], **batch.describe(delta))
            require(canonical(entry) == canonical(expected_entry), "ineligible or altered target")
        bundles.append((group_args, sources, prior))
    require({p.name for p in args.review.iterdir()} == expected, "unexpected review files")
    return bundles


def verify_fields(before, after, stamp):
    """Convergence alone cannot prove preservation of fields ignored by normalization."""
    local = stamp.astimezone(replay.CALENDAR).replace(tzinfo=None)
    for old, new in zip(before["targets"], after["targets"]):
        series = old["series_metadata"]
        changes = series["changes"]
        core = {**old["core"], **changes["core"]}
        metadata = {**series["prior"], **changes["series"]}
        if changes["core"]:
            core["updated_at"] = local
        if changes["series"]:
            metadata["last_refreshed_at"] = local
        require(canonical(core) == canonical(new["core"])
                and canonical(metadata) == canonical(new["series_metadata"]["prior"]), "series field mismatch")
        videos, current = old["videos"], new["videos"]
        require(canonical(videos["primary_after"]) == canonical(current["primary_before"])
                and canonical(current["state"]["created_at"]) == canonical(videos["state"].get("created_at", stamp)),
                "video primary or state creation mismatch")
        rows = {tuple(r["identity"]): r["stored"] for r in current["rows"]}
        desired = {tuple(r["identity"]): r for r in videos["rows"] if r["proposed"]}
        require(rows.keys() == desired.keys(), "video membership mismatch")
        for key, r in desired.items():
            actual, prior = rows[key], r["stored"]
            if prior:
                require(actual["id"] == prior["id"], "video identity replaced")
            require(canonical(actual["created_at"]) == canonical(prior["created_at"] if prior else stamp)
                    and canonical(actual["updated_at"]) == canonical(
                        prior["updated_at"] if r["action"] == "unchanged" else stamp), "video timestamp mismatch")
            for field in replay.videos.VIDEO_COMPARE_FIELDS:
                require(replay.videos.comparable_value(actual[field]) == r["proposed"][field],
                        "video field mismatch")
        primary = current["primary_row"]
        if videos["primary_action"] == "unchanged":
            require(canonical(primary) == canonical(videos["primary_row"]), "primary timestamp changed")
        elif videos["primary_after"]:
            require(primary["selected_at"] == stamp
                    and primary["content_video_id"] == rows[tuple(videos["primary_after"])]["id"],
                    "primary selection mismatch")
        else:
            require(not primary, "primary not removed")


def verify(conn, bundles, stamp=None):
    """After commit use the common persisted application instant, never today's due list."""
    for args, sources, approved in bundles:
        if stamp is None:
            stamp = conn.scalar(text("SELECT last_applied_at FROM public.content_series_fetch_state "
                                     "WHERE content_id=:id"), {"id": sources[0].item["content_id"]})
            require(stamp is not None, "no application timestamp")
        check, pending = replay.prepare_sources(conn, args, sources, as_of=stamp.astimezone(replay.CALENDAR).date())
        actual = check["review"]
        require(not pending and actual["implementation"] == approved["implementation"], "failed convergence")
        replay.verify_bookkeeping(approved, actual, stamp)
        verify_fields(approved, actual, stamp)
    return stamp


def approved_rows(bundles):
    """Only identities covered by exact field and bookkeeping readback may change."""
    targets = [t for _, _, review in bundles for t in review["targets"]]
    series = [t for t in targets if "series_metadata" in t["scopes"]]
    videos = [t for t in targets if "videos" in t["scopes"]]
    return {
        "content": (("id",), {(t["content_id"],) for t in series if t["series_metadata"]["changes"]["core"]}),
        "content_series_metadata": (("content_id",), {
            (t["content_id"],) for t in series if t["series_metadata"]["changes"]["series"]}),
        "content_series_fetch_state": (("content_id",), {(t["content_id"],) for t in series}),
        "content_video_fetch_state": (("content_id", "source"), {(t["content_id"], "tmdb") for t in videos}),
        "content_primary_videos": (("content_id",), {
            (t["content_id"],) for t in videos if t["videos"]["primary_action"] != "unchanged"}),
        "content_videos": (("content_id", "source", "site", "source_video_id"), {
            (t["content_id"], "tmdb", *r["identity"]) for t in videos for r in t["videos"]["rows"]
            if r["action"] in ("added", "updated", "removed")}),
    }


def preservation(conn, args, exclusions, *, check_backup=False):
    raw = conn.connection.driver_connection
    actual = snapshots.transaction_snapshot(raw, exclusions=exclusions)
    conn.execute(text("SET LOCAL timezone='Asia/Kolkata'"))
    require(actual["database"] == args.database and actual["protected_tables"].keys() == exclusions.keys(),
            "incomplete preservation snapshot")
    if check_backup:
        expected = migrations.verified_backup_snapshot(args.backup_manifest, args.database)
        require(all(snapshots.compare_snapshots(expected, actual).values()), "database changed since backup")
    # Upserts can allocate IDs even on conflicts. Sequence advances survive rollback.
    sequences = dict(actual["sequences"])
    sequences.pop("content_videos_id_seq")
    return snapshots.digest(dict(approval=args.approval_sha256, database=args.database,
                                 tables={**actual["tables"], **actual["protected_tables"]},
                                 sequences=sequences, schema=actual["schema_raw_sha256"],
                                 ledger=actual["migration_management"]))


def lock_and_check(conn, args, timings):
    raw = conn.connection.driver_connection
    require(conn.in_transaction() and not raw.autocommit and not conn.in_nested_transaction()
            and conn.get_isolation_level() == "READ COMMITTED", "unsupported transaction")
    conn.execute(text("SET LOCAL lock_timeout='3s'"))
    conn.execute(text("SET LOCAL statement_timeout='20s'"))
    conn.execute(text("SET LOCAL transaction_timeout='60s'"))
    start = monotonic()
    require(conn.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": migrations.MIGRATION_LOCK_KEY}),
            "migration or refresh lock busy")
    # The backup covers every public table. Block writes in a stable order, keep reads available.
    with raw.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
        tables = [sql.Identifier("public", name) for (name,) in cur.fetchall()]
        tables.append(sql.Identifier("insightstream_migrations", "history"))
        cur.execute(sql.SQL("LOCK TABLE {} IN SHARE ROW EXCLUSIVE MODE").format(sql.SQL(",").join(tables)))
    timings["locked"] = monotonic()
    timings["wait"] = timings["locked"] - start
    schema_check(raw, args.database)


def schema_check(raw, target):
    state = migrations.inspect(raw, target)
    require(state["baseline_registered"] and not state["pending"], "unrecognized schema")


def execute(conn, args, plan, timings):
    raw = conn.connection.driver_connection
    database.verify_target(raw, args.database, write=args.apply)
    if args.database != replay.DEVELOPMENT:
        require(database.verify_test_connection(raw)["database"] == args.database, "unknown fixture")
    conn.execute(text("SET LOCAL search_path=pg_catalog,public"))
    conn.execute(text("SET LOCAL timezone='Asia/Kolkata'"))
    if args.apply:
        require(args.confirm_database == args.database and args.backup_manifest, "missing application gate")
        lock_and_check(conn, args, timings)
    else:
        require(conn.scalar(text("SHOW transaction_read_only")) == "on"
                and conn.get_isolation_level() == "REPEATABLE READ", "unsafe verification connection")
        schema_check(raw, args.database)
    bundles = checked_review(args, plan)
    exclusions = approved_rows(bundles)
    if not args.apply:
        stamp = verify(conn, bundles)
        timings["preserved"] = preservation(conn, args, exclusions)
        return stamp
    before = preservation(conn, args, exclusions, check_backup=True)
    plans.validate_plan(conn, plan, args.plan_sha256, WAVE)
    writes = []
    stamp = conn.scalar(text("SELECT transaction_timestamp()"))
    for group, sources, approved in bundles:
        result, actions = replay.prepare_sources(conn, group, sources)
        require(canonical(result["review"]) == canonical(approved) and len(actions) == 2 * len(sources),
                "stale or incomplete wave decision")
        writes.extend(actions)
    require(0 < len(writes) <= 64 and plans.implementation() == plan["code"]
            and stamp.date() == datetime.now(replay.CALENDAR).date(), "changed implementation, date or scope")
    print("Pre-write preservation SHA-256", before, file=sys.stderr, flush=True)
    for action in writes:
        action()
    verify(conn, bundles, stamp)
    timings["preserved"] = preservation(conn, args, exclusions)
    require(timings["preserved"] == before, "unexpected change outside approved rows")
    require(stamp.date() == datetime.now(replay.CALENDAR).date() and plans.implementation() == plan["code"],
            "calendar or implementation changed during application")
    return stamp


def transaction(engine, args):
    """Exactly one connection and one commit boundary. Never retry an ambiguous commit."""
    ev.private_directory(args.root)
    require(args.approval_sha256 and args.plan_sha256, "missing independent digests")
    with os.fdopen(os.open(args.root / "plan.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = read(args.root, "plan.json")
        require(batch.digest(plan) == args.plan_sha256 and plan["database"] == args.database
                and batch.wave_ready(plan, WAVE, args.database), "wrong plan, target or wave size")
        timings = {}
        with engine.connect() as conn:
            start = monotonic()
            with conn.begin():
                stamp = execute(conn, args, plan, timings)
                if not args.apply:
                    conn.rollback()
            end = monotonic()
        return dict(status="committed" if args.apply else "verified", applied_at=stamp.isoformat(),
                    preservation_sha256=timings["preserved"],
                    titles=plan["logical_requests"][WAVE], pending=0, transaction_seconds=end-start,
                    lock_wait_seconds=timings.get("wait"), lock_hold_seconds=end-timings["locked"] if args.apply else None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--review", required=True, type=Path)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--approval-sha256", required=True)
    parser.add_argument("--database", required=True, choices=[replay.DEVELOPMENT])
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-database")
    parser.add_argument("--backup-manifest", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.apply:
            require(args.confirm_database == args.database and args.backup_manifest, "missing application gate")
        else:
            require(not args.confirm_database and not args.backup_manifest, "unexpected verification arguments")
        url = database.target_url(args.database)
        database.verify_url(url, args.database)
        options = r"-c default_transaction_isolation=read\ committed" if args.apply else replay.READ_ONLY
        engine = create_engine(url, connect_args={"options": options})
        try:
            print(canonical(transaction(engine, args)))
        finally:
            engine.dispose()
    except Exception as error:
        label = str(error) if isinstance(error, Refused) else type(error).__name__
        print(f"Wave stopped ({label}). Inspect read-only before any retry.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
