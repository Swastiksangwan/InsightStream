"""Reviewed, transactional reconciliation of one title/source/region at a time."""

import json
import hashlib
import os
import re

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from analytics.scripts.ingestion.availability_snapshot import SnapshotError, digest, identity, validate
from analytics.scripts.common.paths import REPO_ROOT, ensure_backend_import_path

ensure_backend_import_path()
from app.core.database_safety import LOCAL_HOSTS


LOCK_NAMESPACE = 182736453
SCOPE = "content_id=:id AND source_name='tmdb' AND region_code=:region"

# TMDb movie directories verified 2026-12-13. No other Prime aliases are authorized.
PRIME_NAME = "amazon prime video"
PRIME_IDS = frozenset({"119", "9"})
REVIEWED_PRIME_PAIRS = frozenset({("IN", "119"), ("US", "9")})


def target_name(database_url):
    url = make_url(database_url)
    name = url.database or ""
    if (url.drivername not in {"postgresql", "postgresql+psycopg2"} or url.host not in LOCAL_HOSTS
            or url.query or not (name in {"insightstream_db", "insightstream_test"}
                                 or re.fullmatch(r"insightstream_migrate_[0-9a-f]{12}", name))):
        raise SnapshotError("Explicit known local PostgreSQL target required")
    if os.environ.get("INSIGHTSTREAM_ENV") in {"test", "unit-test"} and name == "insightstream_db":
        raise SnapshotError("Tests cannot reconcile development")
    return name


def require_schema(conn):
    if conn.execute(text("SELECT to_regclass('public.content_availability_fetch_state')")).scalar_one() is None:
        raise SnapshotError("Migration 017 is required; deploy it separately after approval")
    if conn.execute(text("SELECT to_regclass('insightstream_migrations.history')")).scalar_one() is None:
        raise SnapshotError("Managed migration 017 provenance is required")
    recorded = conn.execute(text("""SELECT checksum FROM insightstream_migrations.history
        WHERE version=17 AND kind='migration' AND filename='017_availability_collection_state.sql'""")).scalar_one_or_none()
    expected = hashlib.sha256((REPO_ROOT / "backend/migrations/managed/017_availability_collection_state.sql").read_bytes()).hexdigest()
    if recorded != expected:
        raise SnapshotError("Migration 017 history/checksum mismatch; validate the schema before use")


def match_content(conn, item):
    identity(item)
    rows = conn.execute(text("""SELECT c.id,c.content_type FROM public.external_ids e
        JOIN public.content c ON c.id=e.content_id
        WHERE lower(e.source_name)='tmdb' AND e.external_id=:tmdb"""),
        {"tmdb": str(item["tmdb_id"])}).mappings().all()
    if len(rows) != 1 or rows[0]["id"] != item["content_id"] or rows[0]["content_type"] != item["content_type"]:
        raise SnapshotError("Canonical TMDb identity/namespace mismatch; no title-name fallback")


def platform_bindings(conn, offers, region, *, existing=()):
    """Use provider ID first, then an unambiguous name. Never rename a platform.

    Existing availability rows supply the current provider-ID mapping. Conflicts
    require review; a name match must not collapse two different provider IDs.
    """
    rows = [dict(r) for r in conn.execute(text("""SELECT p.id,p.name,p.platform_type,
        COALESCE(jsonb_agg(DISTINCT jsonb_build_array(a.region_code,a.source_provider_id)
            ORDER BY jsonb_build_array(a.region_code,a.source_provider_id))
            FILTER (WHERE a.id IS NOT NULL), '[]'::jsonb) AS pairs
        FROM public.platforms p LEFT JOIN public.content_availability a
          ON a.platform_id=p.id AND a.source_name='tmdb'
        GROUP BY p.id ORDER BY p.id""")).mappings()]
    for row in rows:
        row["provider_ids"] = sorted({p for _, p in row["pairs"] if p is not None})
    # A missing provider in a new response can authorize deletion. Validate
    # stored mappings too, even for an explicitly empty regional snapshot.
    evidence = {}
    for current in existing:
        pid = current["source_provider_id"]
        matches = [r for r in rows if pid in r["provider_ids"]]
        if not pid or len(matches) != 1 or matches[0]["id"] != current["platform_id"]:
            raise SnapshotError("Missing or ambiguous existing platform mapping")
        check_provider(rows, matches[0], pid, matches[0]["name"].strip().casefold(), region)
        evidence[pid] = matches[0]

    bindings, names = {}, {}
    for offer in offers:
        pid, name = offer["source_provider_id"], offer["provider_name"].casefold()
        if pid in bindings:
            if names[pid] != name:
                raise SnapshotError("Provider ID has conflicting names within the snapshot")
            continue
        by_id = [r for r in rows if pid in r["provider_ids"]]
        by_name = [r for r in rows if r["name"].strip().casefold() == name]
        if len(by_id) > 1 or len(by_name) > 1 or (by_id and by_name and by_id[0]["id"] != by_name[0]["id"]):
            raise SnapshotError("Ambiguous/duplicate platform mapping")
        selected = (by_id or by_name or [None])[0]
        check_provider(rows, selected, pid, name, region)
        bindings[pid] = selected["id"] if selected else "new:" + name
        evidence[pid] = selected
        names[pid] = name
    if len(set(bindings.values())) != len(bindings):
        raise SnapshotError("Different provider IDs resolve to the same platform")
    return bindings, evidence


def check_provider(rows, selected, pid, name, region):
    """Only explicitly reviewed TMDb territory/ID pairs may share the Prime name."""
    if selected and selected["platform_type"] != "ott":
        raise SnapshotError("Expected an OTT platform")
    if pid in PRIME_IDS or name == PRIME_NAME:
        if name != PRIME_NAME or pid not in PRIME_IDS or (region, pid) not in REVIEWED_PRIME_PAIRS:
            raise SnapshotError("Unverified regional Amazon Prime Video identity")
        canonical = [r for r in rows if r["name"].strip().casefold() == PRIME_NAME]
        if len(canonical) != 1 or selected != canonical[0]:
            raise SnapshotError("Missing or ambiguous Amazon Prime Video platform")
        if any(r != selected and PRIME_IDS.intersection(r["provider_ids"]) for r in rows):
            raise SnapshotError("Conflicting Amazon Prime Video mapping")
        if any(tuple(pair) not in REVIEWED_PRIME_PAIRS for pair in selected["pairs"]):
            raise SnapshotError("Conflicting regional Amazon Prime Video mapping")
    elif selected and (selected["name"].strip().casefold() == PRIME_NAME
                       or any(stored != pid for _, stored in selected["pairs"])):
        raise SnapshotError("Platform is assigned to a different provider/source type")


def validate_collection_order(state, collected, snapshot_sha256):
    if not state or collected is None:
        return
    last_success = state["last_successful_at"]
    if last_success is not None:
        if collected < last_success:
            raise SnapshotError("Older snapshot skipped; newer offers and source state preserved")
        if collected == last_success:
            if snapshot_sha256 != state["last_snapshot_sha256"]:
                raise SnapshotError("Conflicting snapshots have the same source collection time")
            return
    if state["last_status"] in {"failed", "incomplete"} and collected <= state["last_attempted_at"]:
        raise SnapshotError("Older snapshot skipped; newer provider attempt and retry state preserved")


def inspect_scope(conn, item):
    require_schema(conn)
    match_content(conn, item)
    normalized = validate(item)
    params = {"id": item["content_id"], "region": item["region_code"]}
    existing = [dict(r) for r in conn.execute(text(f"SELECT * FROM public.content_availability WHERE {SCOPE} ORDER BY id"), params).mappings()]
    state = conn.execute(text(f"SELECT * FROM public.content_availability_fetch_state WHERE {SCOPE}"), params).mappings().first()
    state = dict(state) if state else None
    collected = normalized.get("collected")
    snapshot_sha256 = digest(item)
    validate_collection_order(state, collected, snapshot_sha256)
    bindings, evidence = platform_bindings(conn, normalized["offers"], item["region_code"],
                                           existing=existing if normalized["outcome"] != "failed" else ())
    desired = {}
    for offer in normalized["offers"]:
        key = (bindings[offer["source_provider_id"]], offer["availability_type"])
        desired[key] = {**offer, "platform_id": key[0]}
    current = {(r["platform_id"], r["availability_type"]): r for r in existing}
    if len(current) != len(existing):
        raise SnapshotError("Duplicate existing offers prevent safe reconciliation")
    changes = {"added": [], "updated": [], "unchanged": [], "removed": []}
    if normalized["outcome"] != "failed":
        for key, offer in desired.items():
            previous = current.get(key)
            fields = ("source_provider_id", "display_priority", "source_url")
            if previous is None:
                changes["added"].append(offer)
            elif any(previous[f] != offer[f] for f in fields):
                changes["updated"].append({"id": previous["id"], "before": {f: previous[f] for f in fields}, "after": offer})
            else:
                changes["unchanged"].append(previous["id"])
        changes["removed"] = [r for key, r in current.items() if key not in desired]
    if (collected and state and state["last_snapshot_sha256"] == snapshot_sha256
            and state["last_status"] in {"failed", "incomplete"}
            and any(changes[key] for key in ("added", "updated", "removed"))):
        raise SnapshotError("Older snapshot cannot repair offer drift after a newer provider attempt")
    report = {"format": "insightstream-availability-review-v1", "content_id": item["content_id"],
              "region_code": item["region_code"], "source_name": "tmdb", "outcome": normalized["outcome"],
              "snapshot_sha256": snapshot_sha256, "state_sha256": digest([existing, state, evidence]),
              "source_collected_at": collected.isoformat() if collected else None,
              "changes": changes, "counts": {k: len(v) for k, v in changes.items()}}
    return json.loads(json.dumps(report, default=str)), normalized, state


def write_state(conn, item, normalized, changed):
    values = {"id": item["content_id"], "region": item["region_code"], "outcome": normalized["outcome"],
              "signature": normalized["signature"], "snapshot": digest(item), "changed": changed,
              "collected": normalized.get("collected"), "url": normalized.get("source_url"),
              "empty": normalized["outcome"] == "empty"}
    if normalized["outcome"] == "failed":
        conn.execute(text("""INSERT INTO public.content_availability_fetch_state
            (content_id,source_name,region_code,last_attempted_at,last_status,retryable,failure_class,consecutive_failure_count)
            VALUES(:id,'tmdb',:region,:attempted,'failed',:retryable,:failure,1)
            ON CONFLICT(content_id,source_name,region_code) DO UPDATE SET
            last_attempted_at=EXCLUDED.last_attempted_at,last_status='failed',retryable=EXCLUDED.retryable,
            failure_class=EXCLUDED.failure_class,
            consecutive_failure_count=content_availability_fetch_state.consecutive_failure_count+1
            WHERE content_availability_fetch_state.last_attempted_at < EXCLUDED.last_attempted_at"""),
            {**values, "attempted": normalized["attempted"], "retryable": normalized["retryable"], "failure": normalized["failure_class"]})
        return
    conn.execute(text("""INSERT INTO public.content_availability_fetch_state
        (content_id,source_name,region_code,last_attempted_at,last_successful_at,last_applied_at,last_changed_at,
         last_snapshot_sha256,last_request_signature,source_url,successful_empty,last_status)
        VALUES(:id,'tmdb',:region,:collected,:collected,CURRENT_TIMESTAMP,
         CASE WHEN :changed THEN CURRENT_TIMESTAMP END,:snapshot,:signature,:url,:empty,:outcome)
        ON CONFLICT(content_id,source_name,region_code) DO UPDATE SET
        last_attempted_at=GREATEST(content_availability_fetch_state.last_attempted_at,EXCLUDED.last_attempted_at),
        last_successful_at=EXCLUDED.last_successful_at,last_applied_at=EXCLUDED.last_applied_at,
        last_changed_at=CASE WHEN :changed THEN CURRENT_TIMESTAMP ELSE content_availability_fetch_state.last_changed_at END,
        last_snapshot_sha256=EXCLUDED.last_snapshot_sha256,last_request_signature=EXCLUDED.last_request_signature,
        source_url=EXCLUDED.source_url,successful_empty=EXCLUDED.successful_empty,last_status=EXCLUDED.last_status,
        retryable=false,failure_class=NULL,consecutive_failure_count=0"""), values)


def apply_changes(conn, item, report, normalized):
    params = {"id": item["content_id"], "region": item["region_code"]}
    if normalized["outcome"] == "failed":
        write_state(conn, item, normalized, False)
        return
    new_platforms = {}
    for action in ("added", "updated"):
        for change in report["changes"][action]:
            offer = change if action == "added" else change["after"]
            platform_id = offer["platform_id"]
            if isinstance(platform_id, str):
                if platform_id not in new_platforms:
                    new_platforms[platform_id] = conn.execute(text("""INSERT INTO public.platforms(name,platform_type)
                        VALUES(:name,'ott') RETURNING id"""), {"name": offer["provider_name"]}).scalar_one()
                platform_id = new_platforms[platform_id]
            values = {**params, **offer, "platform": platform_id, "collected": normalized["collected"]}
            if action == "added":
                conn.execute(text("""INSERT INTO public.content_availability
                    (content_id,platform_id,availability_type,region_code,source_name,source_provider_id,display_priority,source_url,fetched_at)
                    VALUES(:id,:platform,:availability_type,:region,'tmdb',:source_provider_id,:display_priority,:source_url,:collected)"""), values)
            else:
                conn.execute(text(f"""UPDATE public.content_availability SET source_provider_id=:source_provider_id,
                    display_priority=:display_priority,source_url=:source_url,fetched_at=:collected,updated_at=CURRENT_TIMESTAMP
                    WHERE {SCOPE} AND id=:offer_id"""), {**values, "offer_id": change["id"]})
    for previous in report["changes"]["removed"]:
        conn.execute(text(f"DELETE FROM public.content_availability WHERE {SCOPE} AND id=:offer_id"),
                     {**params, "offer_id": previous["id"]})
    changed = any(report["counts"][key] for key in ("added", "updated", "removed"))
    write_state(conn, item, normalized, changed)


def reconcile(database_url, item, *, apply=False, approved=None, approval_sha256=None, confirmation=None):
    """Read-only preview, or one explicitly approved atomic regional transaction."""
    target = target_name(database_url)
    if apply and (confirmation != target or not isinstance(approved, dict)
                  or approval_sha256 != digest(approved)):
        raise SnapshotError("Apply requires exact database confirmation and reviewed report SHA-256")
    engine = create_engine(database_url)
    try:
        with engine.connect() as conn:
            with conn.begin():
                if not apply:
                    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                conn.execute(text("SET LOCAL timezone='UTC'"))
                conn.execute(text("SET LOCAL search_path=pg_catalog,public"))
                actual = conn.execute(text("SELECT current_database(),current_user,host(inet_server_addr())")).one()
                if actual[0] != target or actual[1] != make_url(database_url).username or actual[2] not in {"127.0.0.1", "::1"}:
                    raise SnapshotError("Actual database/user/server does not match the explicit local target")
                if apply:
                    identity(item)
                    conn.execute(text("SET LOCAL lock_timeout='3s'"))
                    # Provider-ID bindings are shared across titles. Serialize
                    # their resolution before taking the per-title lock.
                    conn.execute(text("SELECT pg_advisory_xact_lock(:namespace,0)"), {"namespace": LOCK_NAMESPACE})
                    conn.execute(text("SELECT pg_advisory_xact_lock(:namespace,:id)"), {"namespace": LOCK_NAMESPACE, "id": item["content_id"]})
                    # Serialize changes to this content identity during reconciliation.
                    conn.execute(text("SELECT id FROM public.content WHERE id=:id FOR UPDATE"), {"id": item["content_id"]})
                    conn.execute(text(f"SELECT id FROM public.content_availability WHERE {SCOPE} FOR UPDATE"),
                                 {"id": item["content_id"], "region": item["region_code"]})
                report, normalized, state = inspect_scope(conn, item)
                report["database"] = target
                if apply:
                    if (state and normalized["outcome"] == "failed"
                            and normalized["attempted"] <= state["last_attempted_at"]):
                        return {**report, "database_writes": False, "execution": "skipped_recorded_or_older_attempt"}
                    same_snapshot = state and state["last_snapshot_sha256"] == digest(item)
                    if same_snapshot and normalized["outcome"] != "failed" and not any(report["counts"][k] for k in ("added", "updated", "removed")):
                        return {**report, "database_writes": False, "execution": "already_applied"}
                    if approved != report:
                        raise SnapshotError("Reviewed preview is stale or incompatible; regenerate and review it")
                    apply_changes(conn, item, report, normalized)
                    if normalized["outcome"] != "failed":
                        verified, _, resulting_state = inspect_scope(conn, item)
                        if (any(verified["counts"][k] for k in ("added", "updated", "removed"))
                                or resulting_state["last_successful_at"] != normalized["collected"]):
                            raise SnapshotError("Post-apply verification failed; regional transaction rolled back")
                return {**report, "database_writes": apply, "execution": "applied" if apply else "preview",
                        "approval_sha256": digest(report)}
    finally:
        engine.dispose()
