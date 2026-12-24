"""Read-only, unforced series/video inventory and deterministic five-title groups."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re

from sqlalchemy import create_engine, text

from analytics.scripts.refresh import content_refresh_planner as planner
from analytics.scripts.refresh import isolated_evidence as ev
from analytics.scripts.refresh import plan_series_refresh, replay_content_refresh as replay
from analytics.scripts.refresh.isolated_evidence import require, tm
from scripts.database_snapshot import digest


@contextmanager
def snapshot():
    target = replay.DEVELOPMENT
    url = replay.database.target_url(target)
    replay.database.verify_url(url, target)
    engine = create_engine(url, connect_args={"options": replay.READ_ONLY})
    try:
        with engine.connect() as conn, conn.begin():
            raw = conn.connection.driver_connection
            replay.database.verify_target(raw, target)
            require(conn.scalar(text("SHOW transaction_read_only")) == "on"
                    and conn.get_isolation_level() == "REPEATABLE READ", "unsafe planner connection")
            conn.execute(text("SET LOCAL search_path=pg_catalog,public"))
            conn.execute(text("SET LOCAL timezone='Asia/Kolkata'"))
            status = replay.migrations.inspect(raw, target)
            require(status["baseline_registered"] and not status["pending"], "unrecognized schema")
            try:
                yield conn
            finally:
                conn.rollback()
    finally:
        engine.dispose()


def catalog(conn):
    """Check the planner's inner join against every local identity, including missing mappings."""
    local = dict(conn.execute(text("SELECT id, tmdb_id FROM public.content")).all())
    rows = []
    while True:
        page = conn.execute(planner.CONTENT_PAGE_QUERY, dict(
            content_id=None, source_id=None, content_type=None, page_size=planner.DEFAULT_PAGE_SIZE,
            after_id=rows[-1]["content_id"] if rows else 0)).mappings().all()
        if not page:
            break
        rows.extend(map(dict, page))
    ids = {r["content_id"] for r in rows}
    require(ids == local.keys() and len(rows) == len(ids),
            f"missing or duplicate TMDb mappings, missing IDs {sorted(local.keys() - ids)}")
    # Bind every row relevant to replay, including absent rows and primary selections.
    state = defaultdict(list)
    languages = defaultdict(set)
    counts = Counter()
    for table in ("content", "external_ids", "content_series_metadata", "content_series_fetch_state",
                  "content_videos", "content_video_fetch_state", "content_primary_videos"):
        key = "id" if table == "content" else "content_id"
        for cid, data in conn.execute(text(f"SELECT {key}, to_jsonb(t) FROM public.{table} t")):
            if table == "external_ids":
                if data["source_name"].lower() != "tmdb":
                    continue
                require(data["source_name"] == "tmdb", f"ambiguous TMDb source for {cid}")
            if table == "content_videos" and data["source"] == "tmdb":
                languages[cid].add(data["language_code"] or "null")
                counts[cid] += 1
            state[cid].append((table, digest(data)))
    for r in rows:
        cid = r["content_id"]
        require(str(local[cid]) == r["source_id"], f"inconsistent TMDb identity for {cid}")
        r.update(state_sha256=digest(sorted(state[cid])), video_count=counts[cid],
                 stored_languages=sorted(languages[cid]))
    return rows


def historical_scope(path):
    """Signed request parameters are language evidence only, never a collection timestamp."""
    name = path[1:].replace("/", "_") + "_details.meta.json"
    try:
        meta = ev.strict_json(ev.read_member(tm.RAW_OUTPUT_DIR, name))
    except FileNotFoundError:
        return []
    params = meta["request_parameters"]
    require(meta["request_path"] == path and meta["source"] == "tmdb" and meta["response_status"] == 200
            and meta["request_signature"] == tm.build_request_signature(path, params),
            "invalid prior language evidence")
    return list(tm.normalize_video_languages(params["include_video_language"]))


def implementation():
    from analytics.scripts.common import paths
    from app.core import database_safety
    from scripts import local_database

    files = [Path(p) for p in (__file__, planner.__file__, plan_series_refresh.__file__,
                               paths.__file__, database_safety.__file__, local_database.__file__)]
    files.extend(Path(__file__).with_name(name) for name in ("refresh_batch_review.py", "apply_refresh_wave.py"))
    return {**replay.implementation(), **{p.name: sha256(p.read_bytes()).hexdigest() for p in files}}


def make_plan(rows, instant, hold, prior_scope, size=5, *, database=replay.DEVELOPMENT):
    require(instant.utcoffset() is not None and 1 <= size <= 5, "invalid reference or group size")
    require(len(set(hold)) == len(hold) and all(type(i) is int and i > 0 for i in hold), "invalid hold list")
    by_id = {row["content_id"]: row for row in rows}
    require(len(by_id) == len(rows), "duplicate internal IDs")
    identities = set()
    for cid, r in by_id.items():
        identity = (r["content_type"], r["source_id"])
        require(type(cid) is int and cid > 0 and identity[0] in ("series", "movie")
                and re.fullmatch("[1-9][0-9]*", identity[1] or "") and identity not in identities,
                f"missing or duplicate media identity for {cid}")
        identities.add(identity)
    due = planner.build_refresh_plan(rows, instant)
    selected = {r["content_id"]: r for r in due}
    inventory = []
    for cid, r in sorted(by_id.items()):
        decisions = {"videos": planner.evaluate_video_refresh(r, instant)}
        if r["content_type"] == "series":
            decisions["series_metadata"] = planner.evaluate_series_refresh(r, instant)
        inventory.append(dict(content_id=cid, title=r["title"], content_type=r["content_type"],
                              tmdb_id=r["source_id"], series_status=r.get("series_status_normalized"),
                              series_success=r.get("series_last_successful_at"),
                              video_success=r.get("video_last_fetched_at"), video_count=r["video_count"],
                              next_episode=r.get("next_episode_air_date"),
                              due=selected.get(cid, {}).get("refresh_scopes", []),
                              decisions={k: dict(selected=d.selected, reason=d.reason, due_at=d.due_at)
                                         for k, d in decisions.items()}))
    waves = {"combined": [], "videos": []}
    blocked = []
    for item in due:
        cid = item["content_id"]
        r = by_id[cid]
        scopes = item["refresh_scopes"]
        if cid in hold or scopes not in (["series_metadata", "videos"], ["videos"]):
            blocked.append(dict(item=item, reason="held for review" if cid in hold else "unsupported scope"))
            continue
        media = "tv" if item["content_type"] == "series" else "movie"
        path = f"/{media}/{item['tmdb_id']}"
        if not re.fullmatch("[a-z]{2}", item["original_language"] or ""):
            blocked.append(dict(item=item, reason="missing or invalid original language"))
            continue
        langs = list(tm.merge_video_languages("en-US", item["original_language"], "en,null"))
        prior = sorted(set(prior_scope(path)) | set(r["stored_languages"]))
        if not set(prior) <= set(langs) or (r["video_count"] and not r.get("video_last_fetched_at")):
            blocked.append(dict(item=item, reason="unsafe language or collection history"))
            continue
        params = dict(language="en-US", append_to_response="videos", include_video_language=",".join(langs))
        wave = "combined" if len(scopes) == 2 else "videos"
        groups = waves[wave]
        if not groups or len(groups[-1]["targets"]) == size:
            groups.append(dict(group=f"{wave}-{len(groups)+1:03}", targets=[]))
        groups[-1]["targets"].append(dict(item=item, path=path, params=params, prior_languages=prior,
                                          signature=tm.build_request_signature(path, params),
                                          state_sha256=r["state_sha256"]))
    counts = {k: sum(len(g["targets"]) for g in groups) for k, groups in waves.items()}
    return ev.strict_json(ev.canonical(dict(
        database=database, reference=instant.isoformat(), group_size=size, hold=sorted(hold),
        inventory=inventory, blocked=blocked, waves=waves, logical_requests=counts,
        retries_per_request=tm.DEFAULT_MAX_RETRIES, due_titles=len(due),
        due_domains=sum(len(i["refresh_scopes"]) for i in due),
        code=implementation()
    )).encode())


def validate_plan(conn, plan, approved, wave):
    require(digest(plan) == approved, "plan digest mismatch")
    rows = catalog(conn)
    instant = ev.timestamp(plan["reference"])
    now = conn.scalar(text("SELECT transaction_timestamp()")).astimezone(timezone.utc)
    require(instant <= now, "future reference")
    actual = make_plan(rows, instant, plan["hold"], historical_scope, plan["group_size"],
                       database=plan["database"])
    require(actual == plan, "plan, code, prior scope or database changed; generate a new plan")
    current = {i["content_id"]: i for i in planner.build_refresh_plan(rows, now)}
    if wave == "combined":
        live_ids = [cid for cid, item in current.items()
                    if cid not in plan["hold"] and item["refresh_scopes"] == ["series_metadata", "videos"]]
        planned = [r["content_id"] for r in plan["inventory"]
                   if r["content_id"] not in plan["hold"] and r["due"] == ["series_metadata", "videos"]]
        require(set(live_ids) == set(planned),
                "combined membership changed; replan")
    for group in plan["waves"][wave]:
        for target in group["targets"]:
            item = target["item"]
            live = current.get(item["content_id"])
            require(live and all(live[k] == item[k] for k in ("refresh_scopes", "priority", "reasons")),
                    "selected work changed eligibility; replan")
