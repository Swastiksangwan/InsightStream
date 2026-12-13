"""Synthetic source receipts and real, isolated PostgreSQL reconciliation."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from analytics.scripts.ingestion.availability_snapshot import FORMAT, GROUPS, SnapshotError, digest, validate
from analytics.scripts.ingestion.availability_reconciliation import reconcile
from analytics.scripts.ingestion import availability_reconciliation as reconciler
from analytics.scripts.ingestion.fetch_tmdb_sample import build_request_signature, save_json, save_cache_metadata
from analytics.scripts.refresh import refresh_availability as runner


COLLECTED = "2026-08-01T12:00:00+00:00"


def snapshot(content_id=1, tmdb_id=27205, region="IN", offers=None, collected=COLLECTED):
    if offers is None:
        offers = {"flatrate": [{"provider_id": 90001, "provider_name": "Synthetic Stream", "display_priority": 1}]}
    link = f"https://www.themoviedb.org/movie/{tmdb_id}/watch?locale={region}"
    raw = json.dumps({"id": tmdb_id, "results": {region: {"link": link, **offers}}})
    path = f"/movie/{tmdb_id}/watch/providers"
    return {"format": FORMAT, "source_name": "tmdb", "content_id": content_id, "tmdb_id": tmdb_id,
            "content_type": "movie", "region_code": region, "outcome": "response", "raw_response": raw,
            "provenance": {"source": "tmdb", "fetched_at": collected, "request_path": path,
                "request_parameters": {}, "request_signature": build_request_signature(path, None),
                "response_status": 200, "response_sha256": hashlib.sha256(raw.encode()).hexdigest()}}


def rewrite(item, transform):
    body = json.loads(item["raw_response"])
    transform(body)
    item["raw_response"] = json.dumps(body)
    item["provenance"]["response_sha256"] = hashlib.sha256(item["raw_response"].encode()).hexdigest()
    return item


def document(result):
    return {k: v for k, v in result.items() if k not in {"execution", "database_writes", "approval_sha256"}}


def apply(item):
    url = os.environ["TEST_DATABASE_URL"]
    report = document(reconcile(url, item))
    return reconciler.reconcile(url, item, apply=True, approved=report,
        approval_sha256=digest(report), confirmation=report["database"])


@pytest.fixture
def catalog_item(db_session):
    row = db_session.execute(text("""SELECT c.id,e.external_id FROM content c JOIN external_ids e ON e.content_id=c.id
        WHERE c.title='Inception' AND e.source_name='tmdb'""")).one()
    return snapshot(row[0], int(row[1]))


def persisted(session):
    return {table: session.execute(text(f"SELECT to_jsonb(t) FROM {table} t ORDER BY to_jsonb(t)::text")).scalars().all()
            for table in ("content_availability", "content_availability_fetch_state", "platforms")}


def state(session, item):
    return session.execute(text("""SELECT * FROM content_availability_fetch_state
        WHERE content_id=:id AND region_code=:region AND source_name='tmdb'"""),
        {"id": item["content_id"], "region": item["region_code"]}).mappings().one()


def test_explicit_empty_and_monetization_categories_are_distinct():
    assert validate(snapshot(offers={k: [] for k in GROUPS}))["outcome"] == "empty"
    provider = {"provider_id": 9, "provider_name": "Synthetic"}
    result = validate(snapshot(offers={group: [provider] for group in GROUPS}))
    assert {o["availability_type"] for o in result["offers"]} == {"streaming", "rent", "buy", "free", "ads"}


@pytest.mark.parametrize("change", [
    lambda i: i.pop("provenance"),
    lambda i: i["provenance"].update(fetched_at="2026-08-01"),
    lambda i: i["provenance"].update(fetched_at="2999-01-01T00:00:00Z"),
    lambda i: i["provenance"].update(response_status=500),
    lambda i: i["provenance"].update(request_signature="0" * 64),
    lambda i: i["provenance"].update(request_path="/tv/27205/watch/providers"),
    lambda i: i.update(raw_response="{}"),
    lambda i: rewrite(i, lambda b: b.update(partial=True)),
    lambda i: rewrite(i, lambda b: b.update(id=123)),
    lambda i: rewrite(i, lambda b: b.pop("results")),
    lambda i: rewrite(i, lambda b: b.update(results={})),
    lambda i: rewrite(i, lambda b: b["results"]["IN"].update(flatrate=None)),
    lambda i: rewrite(i, lambda b: b["results"]["IN"].update(flatrate=[{}])),
    lambda i: rewrite(i, lambda b: b["results"]["IN"].update(unknown=[])),
    lambda i: rewrite(i, lambda b: b["results"]["IN"].pop("flatrate")),
    lambda i: rewrite(i, lambda b: b["results"]["IN"].update(flatrate=[])),
    lambda i: rewrite(i, lambda b: b["results"]["IN"].update(link="https://evil.example/watch")),
    lambda i: rewrite(i, lambda b: b["results"]["IN"].update(link="https://www.themoviedb.org/movie/27205/watch?locale=US")),
])
def test_invalid_incomplete_or_unknown_provenance_never_authorizes_deletion(change):
    item = snapshot()
    change(item)
    with pytest.raises(SnapshotError):
        validate(item)


def test_insertion_update_removal_and_idempotency_preserve_identical_rows(db_session, catalog_item):
    result = apply(catalog_item)
    assert result["counts"]["added"] == 1
    first = dict(state(db_session, catalog_item))
    before = persisted(db_session)
    assert apply(catalog_item)["execution"] == "already_applied"
    assert persisted(db_session) == before
    newer = deepcopy(catalog_item)
    newer["provenance"]["fetched_at"] = "2026-08-02T12:00:00Z"
    result = apply(newer)
    assert result["counts"]["updated"] == result["counts"]["removed"] == 0
    assert state(db_session, catalog_item)["last_changed_at"] == first["last_changed_at"]
    # Priority changes retain the same offer row and record an actual change.
    row_id = result["changes"]["unchanged"][0]
    newer["provenance"]["fetched_at"] = "2026-08-03T12:00:00Z"
    rewrite(newer, lambda b: b["results"]["IN"]["flatrate"][0].update(display_priority=5))
    result = apply(newer)
    assert result["changes"]["updated"][0]["id"] == row_id
    assert state(db_session, newer)["last_successful_at"] == datetime(2026, 8, 3, 12, tzinfo=timezone.utc)
    empty = snapshot(catalog_item["content_id"], catalog_item["tmdb_id"], offers={g: [] for g in GROUPS}, collected="2026-08-04T12:00:00Z")
    result = apply(empty)
    assert result["counts"]["removed"] == 1 and result["counts"]["added"] == 0
    assert state(db_session, empty)["successful_empty"] is True
    assert state(db_session, empty)["last_status"] == "empty"


@pytest.mark.parametrize("defect", ["missing_region", "malformed", "partial", "old", "namespace", "provenance"])
def test_rejected_snapshot_preserves_every_persisted_row(db_session, catalog_item, defect):
    apply(catalog_item)
    bad = deepcopy(catalog_item)
    if defect == "missing_region": rewrite(bad, lambda b: b.update(results={}))
    elif defect == "malformed": rewrite(bad, lambda b: b["results"]["IN"].update(flatrate=None))
    elif defect == "partial": rewrite(bad, lambda b: b["results"]["IN"].update(partial=True))
    elif defect == "old": bad["provenance"]["fetched_at"] = "2026-07-01T00:00:00Z"
    elif defect == "namespace": bad["content_type"] = "series"
    else: bad.pop("provenance")
    before = persisted(db_session)
    with pytest.raises(SnapshotError): apply(bad)
    assert persisted(db_session) == before


def test_other_regions_sources_and_titles_survive_empty_snapshot(db_session, catalog_item):
    apply(catalog_item)
    us = snapshot(catalog_item["content_id"], catalog_item["tmdb_id"], region="US")
    apply(us)
    db_session.execute(text("""INSERT INTO content_availability(content_id,platform_id,availability_type,region_code,source_name)
        SELECT :id,id,'streaming','IN','synthetic_other' FROM platforms WHERE name='Synthetic Stream'"""), {"id": catalog_item["content_id"]})
    db_session.commit()
    unrelated = db_session.execute(text("SELECT to_jsonb(t) FROM content_availability t WHERE content_id<>:id OR region_code<>'IN' OR source_name<>'tmdb' ORDER BY id"), {"id": catalog_item["content_id"]}).scalars().all()
    empty = snapshot(catalog_item["content_id"], catalog_item["tmdb_id"], offers={g: [] for g in GROUPS}, collected="2026-08-04T12:00:00Z")
    apply(empty)
    assert db_session.execute(text("SELECT to_jsonb(t) FROM content_availability t WHERE content_id<>:id OR region_code<>'IN' OR source_name<>'tmdb' ORDER BY id"), {"id": catalog_item["content_id"]}).scalars().all() == unrelated


def test_duplicate_provider_mapping_rolls_back_without_platform_changes(db_session, catalog_item):
    apply(catalog_item)
    db_session.execute(text("INSERT INTO platforms(name,platform_type) VALUES('Conflicting Synthetic','ott')"))
    db_session.execute(text("""INSERT INTO content_availability(content_id,platform_id,availability_type,region_code,source_name,source_provider_id)
        SELECT :id,id,'buy','US','tmdb','90001' FROM platforms WHERE name='Conflicting Synthetic'"""), {"id": catalog_item["content_id"]})
    db_session.commit()
    before = persisted(db_session)
    with pytest.raises(SnapshotError, match="mapping"): apply(catalog_item)
    assert persisted(db_session) == before


def test_dry_run_is_read_only_and_stale_review_is_rejected(db_session, catalog_item):
    url = os.environ["TEST_DATABASE_URL"]
    before = persisted(db_session)
    report = document(reconcile(url, catalog_item))
    assert persisted(db_session) == before
    assert report["counts"]["added"] == 1
    db_session.execute(text("INSERT INTO platforms(name,platform_type) VALUES('Synthetic Stream','ott')"))
    db_session.commit()
    before = persisted(db_session)
    with pytest.raises(SnapshotError, match="stale"):
        reconcile(url, catalog_item, apply=True, approved=report, approval_sha256=digest(report), confirmation=report["database"])
    assert persisted(db_session) == before


def test_mid_apply_exception_rolls_back_offers_platforms_and_state(db_session, catalog_item, monkeypatch):
    before = persisted(db_session)
    def failure(*args, **kwargs): raise RuntimeError("simulated interruption after offer writes")
    with monkeypatch.context() as patch:
        patch.setattr(reconciler, "write_state", failure)
        with pytest.raises(RuntimeError, match="interruption"): apply(catalog_item)
    assert persisted(db_session) == before
    assert apply(catalog_item)["counts"]["added"] == 1


@pytest.mark.parametrize("http_status,retryable", [(429, True), (503, True), (404, False), (401, False), (501, False)])
def test_provider_failure_retains_good_offers_and_original_success_time(db_session, catalog_item, http_status, retryable):
    apply(catalog_item)
    previous = dict(state(db_session, catalog_item))
    offers = db_session.execute(text('SELECT to_jsonb(t) FROM content_availability t ORDER BY id')).scalars().all()
    failure = deepcopy(catalog_item)
    failure.update(outcome="failed", attempted_at="2026-08-02T12:00:00Z")
    failure.pop("raw_response")
    failure["provenance"]["response_status"] = http_status
    apply(failure)
    persisted_state = state(db_session, failure)
    assert persisted_state["last_status"] == "failed" and persisted_state["retryable"] is retryable
    assert persisted_state["last_successful_at"] == previous["last_successful_at"]
    assert persisted_state["last_changed_at"] == previous["last_changed_at"]
    assert persisted_state["last_snapshot_sha256"] == previous["last_snapshot_sha256"]
    assert db_session.execute(text('SELECT to_jsonb(t) FROM content_availability t ORDER BY id')).scalars().all() == offers
    apply(failure)  # Same failed collection is not counted twice.
    assert state(db_session, failure)["consecutive_failure_count"] == 1


def test_cache_preconditions_do_not_issue_http_or_poison_state(db_session, catalog_item, monkeypatch, tmp_path):
    apply(catalog_item)
    before = persisted(db_session)
    def no_http(*a, **k): raise AssertionError("No network permitted")
    monkeypatch.setattr("analytics.scripts.ingestion.fetch_tmdb_sample.fetch_tmdb_json", no_http)
    target = {"id": catalog_item["content_id"], "tmdb_id": catalog_item["tmdb_id"], "content_type": "movie"}
    with pytest.raises(SnapshotError, match="blocked"):
        runner.collect(target, "IN", offline=True, cache_dir=tmp_path)
    assert persisted(db_session) == before


def test_expired_verified_cache_replay_preserves_collection_time(tmp_path):
    item = snapshot()
    path = tmp_path / "movie_27205_watch_providers_v2.json"
    save_json(path, json.loads(item['raw_response']))
    api_path = '/movie/27205/watch/providers'
    save_cache_metadata(path, api_path, None, build_request_signature(api_path, None), COLLECTED)
    target = {"id": 1, "tmdb_id": 27205, "content_type": "movie"}
    with pytest.raises(SnapshotError, match="blocked"): runner.collect(target, "IN", cache_dir=tmp_path)
    result = runner.collect(target, "IN", offline=True, cache_dir=tmp_path)
    assert validate(result)["collected"].isoformat() == COLLECTED


@pytest.mark.parametrize("status, duplicate_key", [(200, True), (206, False), (200, False)])
def test_online_collection_checks_wire_response_before_caching(tmp_path, monkeypatch, status, duplicate_key):
    from requests import Response
    from analytics.scripts.ingestion import fetch_tmdb_sample as tmdb

    body = snapshot()["raw_response"]
    if duplicate_key:
        body = body.replace('"flatrate":', '"flatrate": [{"provider_id": 7, "provider_name": "Earlier"}], "flatrate":', 1)
    response = Response()
    response.status_code = status
    response.encoding = "utf-8"
    response._content = body.encode("utf-8")
    monkeypatch.setattr(tmdb.requests, "get", lambda *args, **kwargs: response)
    target = {"id": 1, "tmdb_id": 27205, "content_type": "movie"}

    if duplicate_key or status != 200:
        with pytest.raises(SnapshotError, match="incomplete"):
            runner.collect(target, "IN", network=True, token="synthetic", cache_dir=tmp_path)
        assert not list(tmp_path.iterdir())
    else:
        receipt = runner.collect(target, "IN", network=True, token="synthetic", cache_dir=tmp_path)
        assert validate(receipt)["offers"][0]["source_provider_id"] == "90001"
        assert runner.collect(target, "IN", offline=True, cache_dir=tmp_path) == receipt


def test_old_receipts_and_cache_cannot_bypass_wire_validation(tmp_path):
    item = snapshot()
    item["format"] = "insightstream-availability-snapshot-v1"
    with pytest.raises(SnapshotError, match="Unknown snapshot format"):
        validate(item)
    cache = tmp_path / "movie_27205_watch_providers.json"
    save_json(cache, json.loads(item["raw_response"]))
    request_path = item["provenance"]["request_path"]
    save_cache_metadata(cache, request_path, None, build_request_signature(request_path, None), COLLECTED)
    target = {"id": 1, "tmdb_id": 27205, "content_type": "movie"}
    with pytest.raises(SnapshotError, match="blocked"):
        runner.collect(target, "IN", offline=True, cache_dir=tmp_path)


@pytest.mark.parametrize("url", ["postgresql://local@localhost/unknown", "postgresql://local@remote/insightstream_db", "postgresql://local@localhost/insightstream_db"])
def test_unknown_or_development_test_target_rejected_before_connection(url):
    with pytest.raises(SnapshotError): reconcile(url, snapshot())


def test_availability_cadence_empty_failure_and_force():
    now = datetime(2026, 8, 10, tzinfo=timezone.utc)
    old = now - timedelta(days=1)
    base = {"last_status": "empty", "last_successful_at": old, "successful_empty": True}
    assert runner.eligibility({}, None, now) == (True, "never_verified_for_region")
    assert runner.eligibility({}, base, now) == (False, "fresh_empty")
    assert runner.eligibility({}, base, now, True) == (True, "forced_recheck")
    assert runner.eligibility({}, {**base, "last_successful_at": now-timedelta(days=8)}, now)[0]
    failed = {**base, "last_status": "failed", "last_attempted_at": old, "retryable": True, "consecutive_failure_count": 1}
    assert runner.eligibility({}, failed, now) == (True, "provider_retry_due")
    assert runner.eligibility({}, {**failed, "consecutive_failure_count": 3}, now) == (False, "manual_review_required")


def test_api_selected_region_and_default_fallback_are_explicit(client, content_id_by_title):
    content_id = content_id_by_title("US Availability Fixture")
    fallback = client.get(f"/content/{content_id}/details").json()
    assert fallback["platforms"] and {p["region_code"] for p in fallback["platforms"]} == {"US"}
    assert fallback["availability"]["requested_region"] == "IN"
    assert fallback["availability"]["is_fallback"] is True
    assert fallback["availability"]["last_verified_at"] is None
    india = client.get(f"/content/{content_id}/details?region=IN").json()
    assert india["platforms"] == [] and india["availability"]["is_fallback"] is False
    us = client.get(f"/content/{content_id}/details?region=us").json()
    assert us["platforms"] and us["availability"]["displayed_region"] == "US"
    assert us["availability"]["is_fallback"] is False


def test_verified_empty_suppresses_legacy_detail_discovery_and_home(client, db_session, catalog_item):
    from app.services.content_service import fetch_home_platforms_for_ids
    cid = catalog_item["content_id"]
    legacy_name = db_session.execute(text("SELECT p.name FROM content_platforms cp JOIN platforms p ON p.id=cp.platform_id WHERE cp.content_id=:id LIMIT 1"), {"id": cid}).scalar_one()
    empty = snapshot(cid, catalog_item["tmdb_id"], offers={g: [] for g in GROUPS})
    apply(empty)
    result = client.get(f"/content/{cid}/details").json()
    assert result["platforms"] == []
    assert result["availability"]["successful_empty"] is True
    assert result["availability"]["last_verified_at"] == COLLECTED.replace("+00:00", "Z")
    assert cid not in fetch_home_platforms_for_ids(db_session, {cid})
    for path in ("/content/discover", f"/content/by-platform/{legacy_name}"):
        data = client.get(path, params={"platform": legacy_name, "region": "IN", "limit": 100}).json()
        assert cid not in {item["id"] for item in data["items"]}


def test_monetization_and_two_providers_cannot_collapse_to_one_platform(db_session, catalog_item):
    provider = {"provider_id": 90001, "provider_name": "Synthetic Stream", "display_priority": 1}
    item = snapshot(catalog_item["content_id"], catalog_item["tmdb_id"], offers={k: [provider] for k in GROUPS})
    assert apply(item)["counts"]["added"] == 5
    assert db_session.execute(text("SELECT count(*) FROM content_availability WHERE content_id=:id AND source_provider_id='90001'"), {"id": item["content_id"]}).scalar_one() == 5
    bad = deepcopy(item)
    bad["provenance"]["fetched_at"] = "2026-08-02T00:00:00Z"
    rewrite(bad, lambda b: b["results"]["IN"]["buy"][0].update(provider_id=90002))
    before = persisted(db_session)
    with pytest.raises(SnapshotError): apply(bad)
    assert persisted(db_session) == before


def test_concurrent_apply_is_blocked_without_partial_changes(db_session, catalog_item):
    report = document(reconcile(os.environ["TEST_DATABASE_URL"], catalog_item))
    before = persisted(db_session)
    db_session.execute(text("SELECT pg_advisory_xact_lock(:namespace,0)"), {"namespace": reconciler.LOCK_NAMESPACE})
    with pytest.raises(SQLAlchemyError):
        reconcile(os.environ["TEST_DATABASE_URL"], catalog_item, apply=True, approved=report,
                  approval_sha256=digest(report), confirmation=report["database"])
    assert persisted(db_session) == before
    db_session.rollback()


def test_database_enforces_preview_read_only(db_session, catalog_item, monkeypatch):
    before = persisted(db_session)
    def accidental_write(conn, item):
        conn.execute(text("INSERT INTO platforms(name,platform_type) VALUES('Must Not Exist','ott')"))
    monkeypatch.setattr(reconciler, "inspect_scope", accidental_write)
    with pytest.raises(SQLAlchemyError): reconcile(os.environ["TEST_DATABASE_URL"], catalog_item)
    assert persisted(db_session) == before


def test_interrupted_batch_retries_only_unfinished_scope(db_session, catalog_item, monkeypatch):
    apply(catalog_item)
    # The shared fixture reuses a placeholder ID for unrelated services.
    # Give the second movie's existing offer a unique binding so the test
    # reaches the intended interruption after the removal.
    db_session.execute(text("""UPDATE content_availability SET source_provider_id='8'
        WHERE platform_id=(SELECT id FROM platforms WHERE name='Netflix')"""))
    db_session.commit()
    second = db_session.execute(text("""SELECT c.id,e.external_id FROM content c JOIN external_ids e ON e.content_id=c.id
        WHERE c.content_type='movie' AND c.id<>:id AND e.source_name='tmdb' ORDER BY c.id LIMIT 1"""), {"id": catalog_item["content_id"]}).one()
    item = snapshot(second[0], int(second[1]))
    before = persisted(db_session)
    with monkeypatch.context() as patch:
        def interrupt(*args, **kwargs): raise RuntimeError("batch interruption")
        patch.setattr(reconciler, "write_state", interrupt)
        with pytest.raises(RuntimeError): apply(item)
    assert persisted(db_session) == before
    assert apply(catalog_item)["execution"] == "already_applied"
    assert apply(item)["execution"] == "applied"
    assert state(db_session, item)["last_successful_at"] == datetime.fromisoformat(COLLECTED)


def test_provider_rename_preserves_established_platform_identity(db_session, catalog_item):
    apply(catalog_item)
    platform_id = db_session.execute(text("SELECT id FROM platforms WHERE name='Synthetic Stream'")).scalar_one()
    newer = deepcopy(catalog_item)
    newer["provenance"]["fetched_at"] = "2026-08-02T12:00:00Z"
    rewrite(newer, lambda b: b["results"]["IN"]["flatrate"][0].update(provider_name="Renamed Provider"))
    result = apply(newer)
    assert result["counts"]["added"] == result["counts"]["updated"] == 0
    assert db_session.execute(text("SELECT name FROM platforms WHERE id=:id"), {"id": platform_id}).scalar_one() == "Synthetic Stream"


def test_modified_review_requires_new_explicit_approval(catalog_item):
    url = os.environ["TEST_DATABASE_URL"]
    review = document(reconcile(url, catalog_item))
    checksum = digest(review)
    review["counts"]["removed"] = 0
    review["outcome"] = "empty"
    with pytest.raises(SnapshotError, match="confirmation"):
        reconcile(url, catalog_item, apply=True, approved=review, approval_sha256=checksum, confirmation=review["database"])


def test_malformed_online_response_is_not_a_transport_failure_or_empty(db_session, catalog_item, monkeypatch, tmp_path):
    from analytics.scripts.ingestion import fetch_tmdb_sample as tmdb
    apply(catalog_item)
    before = persisted(db_session)
    def malformed(*a, **k): raise tmdb.TmdbFetchError("synthetic malformed response", failure_class="normalization_review")
    monkeypatch.setattr(tmdb, "fetch_tmdb_json", malformed)
    target = {"id": catalog_item["content_id"], "tmdb_id": catalog_item["tmdb_id"], "content_type": "movie"}
    with pytest.raises(SnapshotError, match="incomplete"):
        runner.collect(target, "IN", network=True, token="synthetic-token", cache_dir=tmp_path)
    assert persisted(db_session) == before


def test_failure_collection_receipt_never_includes_provider_error_text(monkeypatch, tmp_path):
    from analytics.scripts.ingestion import fetch_tmdb_sample as tmdb
    def failed(*a, **k): raise tmdb.TmdbFetchError("private upstream text", status_code=429, retryable=True)
    monkeypatch.setattr(tmdb, "fetch_tmdb_json", failed)
    receipt = runner.collect({"id": 1, "tmdb_id": 27205, "content_type": "movie"}, "US", network=True, token="synthetic-token", cache_dir=tmp_path)
    assert "private upstream text" not in json.dumps(receipt)
    assert validate(receipt)["retryable"] is True


def test_old_failure_receipt_does_not_poison_newer_success(db_session, catalog_item):
    apply(catalog_item)
    previous = persisted(db_session)
    old = deepcopy(catalog_item)
    old.update(outcome="failed", attempted_at="2026-07-01T00:00:00Z")
    old.pop("raw_response")
    old["provenance"]["response_status"] = 404
    result = apply(old)
    assert result["database_writes"] is False
    assert result["execution"] == "skipped_recorded_or_older_attempt"
    assert persisted(db_session) == previous


def test_cached_success_cannot_clear_a_newer_provider_failure():
    successful = datetime.fromisoformat(COLLECTED)
    failed = successful + timedelta(days=2)
    last_snapshot = digest(snapshot())
    previous = {
        "last_successful_at": successful,
        "last_snapshot_sha256": last_snapshot,
        "last_status": "failed",
        "last_attempted_at": failed,
    }
    # Exact replay can reach the unchanged-offer no-op check.
    reconciler.validate_collection_order(previous, successful, last_snapshot)
    for collected in (successful + timedelta(days=1), failed):
        with pytest.raises(SnapshotError, match="newer provider attempt"):
            reconciler.validate_collection_order(previous, collected, "different snapshot")
    reconciler.validate_collection_order(previous, failed + timedelta(seconds=1), "new snapshot")


@pytest.fixture
def prime_platform(db_session):
    platform = db_session.execute(text("""INSERT INTO platforms(name,platform_type)
        VALUES ('Amazon Prime Video','ott') RETURNING id""")).scalar_one()
    db_session.commit()
    return platform


def provider_item(item, region, pid, name="Amazon Prime Video"):
    return snapshot(item["content_id"], item["tmdb_id"], region=region,
                    offers={"flatrate": [{"provider_id": pid, "provider_name": name}]})


def test_unconfirmed_prime_pairs_blocked(db_session, catalog_item, prime_platform, monkeypatch):
    assert reconciler.REVIEWED_PRIME_PAIRS == {("IN", "119"), ("US", "9")}
    monkeypatch.setattr(reconciler, "REVIEWED_PRIME_PAIRS", frozenset())
    before = persisted(db_session)
    for region, pid in (("IN", 119), ("US", 9)):
        with pytest.raises(SnapshotError, match="Unverified"):
            apply(provider_item(catalog_item, region, pid))
    assert persisted(db_session) == before


def test_regional_prime_ids_preserved(db_session, catalog_item, prime_platform):
    for region, pid in (("IN", 119), ("US", 9)):
        receipt = provider_item(catalog_item, region, pid)
        assert apply(receipt)["counts"]["added"] == 1
        receipt["provenance"]["fetched_at"] = "2026-08-02T12:00:00Z"
        rewrite(receipt, lambda b: b["results"][region]["flatrate"][0].update(display_priority=7))
        assert apply(receipt)["counts"]["updated"] == 1
        assert apply(receipt)["execution"] == "already_applied"
    assert db_session.execute(text("""SELECT region_code, source_provider_id, display_priority
        FROM content_availability WHERE platform_id=:p ORDER BY 1"""),
        {"p": prime_platform}).all() == [("IN", "119", 7), ("US", "9", 7)]


@pytest.mark.parametrize("region,pid,name", [
    ("IN", 9, "Amazon Prime Video"), ("US", 119, "Amazon Prime Video"),
    ("IN", 119, "Amazon Video"), ("US", 9, "Prime Video"),
    ("IN", 2100, "Amazon Prime Video"), ("US", 9, "Amazon Prime Video with Ads"),
])
def test_prime_identity_conflict_rejected(db_session, catalog_item, prime_platform,
                                          region, pid, name):
    before = persisted(db_session)
    with pytest.raises(SnapshotError):
        apply(provider_item(catalog_item, region, pid, name))
    assert persisted(db_session) == before


def test_prime_requires_canonical_platform(db_session, catalog_item):
    with pytest.raises(SnapshotError, match="Missing"):
        apply(provider_item(catalog_item, "IN", 119))


def test_distinct_amazon_services(db_session, catalog_item, prime_platform):
    variants = {9: "Amazon Prime Video", 10: "Amazon Video", 2100: "Amazon Prime Video with Ads",
                613: "Amazon Prime Video Free with Ads"}
    item = snapshot(catalog_item["content_id"], catalog_item["tmdb_id"], region="US",
                    offers={"flatrate": [{"provider_id": k, "provider_name": v} for k, v in variants.items()]})
    assert apply(item)["counts"]["added"] == 4
    rows = db_session.execute(text("""SELECT source_provider_id,p.name FROM content_availability a
        JOIN platforms p ON a.platform_id=p.id WHERE content_id=:id AND region_code='US'"""),
        {"id": catalog_item["content_id"]}).all()
    assert {int(pid): name for pid, name in rows} == variants


@pytest.mark.parametrize("wrong_platform", [True, False])
def test_prime_rejects_conflicting_stored_sibling(db_session, catalog_item, prime_platform, wrong_platform):
    db_session.execute(text("""INSERT INTO content_availability
        (content_id,platform_id,region_code,availability_type,source_name,source_provider_id)
        SELECT :id,id,:region,'buy','tmdb','9' FROM platforms WHERE name=:name"""),
        {"id": catalog_item["content_id"], "region": "US" if wrong_platform else "IN",
         "name": "Netflix" if wrong_platform else "Amazon Prime Video"})
    db_session.commit()
    before = persisted(db_session)
    with pytest.raises(SnapshotError):
        apply(provider_item(catalog_item, "IN", 119))
    assert persisted(db_session) == before


def test_ambiguous_removal_blocked_even_for_empty(db_session, catalog_item):
    apply(catalog_item)
    db_session.execute(text("""INSERT INTO content_availability
        (content_id,platform_id,region_code,availability_type,source_name,source_provider_id)
        SELECT :id,id,'US','buy','tmdb','90001' FROM platforms WHERE name='Netflix'"""),
        {"id": catalog_item["content_id"]})
    db_session.commit()
    before = persisted(db_session)
    empty = snapshot(catalog_item["content_id"], catalog_item["tmdb_id"],
                     offers={k: [] for k in GROUPS}, collected="2026-08-02T00:00:00Z")
    with pytest.raises(SnapshotError, match="ambiguous"):
        apply(empty)
    assert persisted(db_session) == before
    failure = deepcopy(empty)
    failure.update(outcome="failed", attempted_at="2026-08-02T00:00:00Z")
    failure["provenance"]["response_status"] = 429
    failure.pop("raw_response")
    apply(failure)
    assert state(db_session, failure)["last_status"] == "failed"
    assert persisted(db_session)["content_availability"] == before["content_availability"]


def test_breaking_bad_netflix_india_preserves_us(db_session, content_id_by_title):
    cid = content_id_by_title("Breaking Bad")
    db_session.execute(text("""UPDATE content_availability SET source_provider_id='8'
        WHERE platform_id=(SELECT id FROM platforms WHERE name='Netflix')"""))
    db_session.commit()
    for region in ("US", "IN"):
        item = snapshot(cid, 1396, region=region,
                        offers={"flatrate": [{"provider_id": 8, "provider_name": "Netflix", "display_priority": 1}]})
        item["content_type"] = "series"
        path = "/tv/1396/watch/providers"
        item["provenance"].update(request_path=path, request_signature=build_request_signature(path, None))
        rewrite(item, lambda b: b["results"][region].update(
            link=f"https://www.themoviedb.org/tv/1396-breaking-bad/watch?locale={region}"))
        assert apply(item)["counts"]["added"] == 1
        if region == "US":
            us_before = [a for a in persisted(db_session)["content_availability"] if a["region_code"] == "US"]
    assert apply(item)["execution"] == "already_applied"
    assert [a for a in persisted(db_session)["content_availability"] if a["region_code"] == "US"] == us_before


def test_review_binds_removed_provider_territories(db_session, catalog_item):
    apply(catalog_item)
    empty = snapshot(catalog_item["content_id"], catalog_item["tmdb_id"], offers={k: [] for k in GROUPS},
                     collected="2026-08-02T00:00:00Z")
    url = os.environ["TEST_DATABASE_URL"]
    report = document(reconcile(url, empty))
    db_session.execute(text("""INSERT INTO content_availability
        (content_id,platform_id,region_code,availability_type,source_name,source_provider_id)
        SELECT :id,id,'US','buy','tmdb','90001' FROM platforms WHERE name='Synthetic Stream'"""),
        {"id": catalog_item["content_id"]})
    db_session.commit()
    before = persisted(db_session)
    with pytest.raises(SnapshotError, match="stale"):
        reconcile(url, empty, apply=True, approved=report, approval_sha256=digest(report),
                  confirmation=report["database"])
    assert persisted(db_session) == before
