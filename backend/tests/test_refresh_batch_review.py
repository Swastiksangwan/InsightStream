"""Only synthetic captures and protected PostgreSQL fixtures. No network or shared files."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import json
import socket
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from analytics.scripts.refresh import refresh_batch_plan as plans
from analytics.scripts.refresh import refresh_batch_review as batch
from analytics.scripts.refresh.isolated_evidence import Refused, tm

NOW = datetime(2025, 6, 1, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("network or shared cache access")
    monkeypatch.delenv(tm.TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(tm.requests.sessions.Session, "request", forbidden)
    monkeypatch.setattr(tm, "fetch_or_reuse_json", forbidden)
    monkeypatch.setattr(plans, "historical_scope", lambda _: ["en", "null"])


def row(i, movie=False):
    return dict(content_id=i, source_id=str(8000000+i), title=f"Fixture {i}",
                content_type="movie" if movie else "series", original_language="hi" if i == 1 else "en",
                has_series_metadata=not movie, series_status_normalized=None if movie else "ongoing",
                release_date="2020-01-01", series_last_successful_at=None, video_count=0,
                stored_languages=[], state_sha256=str(i))


def plan_rows(rows, hold=()):
    return plans.make_plan(rows, NOW, hold, plans.historical_scope)


def test_full_plan_order_coverage_and_final_groups():
    rows = [row(i, i > 87) for i in range(1, 196)]
    for r in rows[32:87]:
        r["series_status_normalized"] = "ended"
    plan = plan_rows(rows)
    assert plan == plan_rows(rows[::-1])
    assert (plan["due_titles"], plan["due_domains"]) == (195, 227)
    assert plan["logical_requests"] == {"combined": 32, "videos": 163}
    for wave, sizes in [("combined", [5]*6+[2]), ("videos", [5]*32+[3])]:
        assert [len(g["targets"]) for g in plan["waves"][wave]] == sizes
    assert plan_rows([], ())["due_titles"] == 0
    held = plan_rows(rows, [1])
    assert held["blocked"][0]["item"]["content_id"] == 1
    assert held["logical_requests"]["combined"] == 31


def test_thresholds_and_manual_review():
    due = row(1)
    due.update(series_last_successful_at=NOW-timedelta(days=7), video_last_fetch_status="success",
               video_last_fetched_at=NOW-timedelta(days=30))
    assert plan_rows([due])["inventory"][0]["due"] == ["videos"]
    due.update(video_last_fetch_status="failed", video_last_fetch_retryable=True,
               video_last_attempted_at=NOW-timedelta(hours=23), video_consecutive_failure_count=1)
    assert plan_rows([due])["due_titles"] == 0
    due.update(video_consecutive_failure_count=3)
    assert plan_rows([due])["inventory"][0]["decisions"]["videos"]["reason"] == "manual_review_required"


def test_duplicate_ids_and_language_guards():
    for rows in ([row(1), row(1)], [row(1), dict(row(2), source_id="8000001")]):
        with pytest.raises(Refused, match="duplicate"):
            plan_rows(rows)
    blocked = plan_rows([dict(row(1), stored_languages=["de"])])
    assert blocked["logical_requests"]["combined"] == 0 and blocked["blocked"]
    with pytest.raises(Refused):
        plans.make_plan([row(1)], NOW, [], plans.historical_scope, 6)


def response(url, **kwargs):
    assert kwargs["allow_redirects"] is False
    assert kwargs["params"]["append_to_response"] == "videos"
    tid = int(url.split("/")[-1])
    i = tid - 8000000
    language = "hi" if i == 1 else "en"
    video = dict(iso_639_1=language, iso_3166_1="IN", name="Official Trailer", site="YouTube",
                 key="ABCDEF12345", type="Trailer", size=1080, official=True, published_at="2020-01-01T00:00:00Z")
    body = dict(id=tid, original_language=language, videos=dict(results=[video]))
    if "/tv/" in url:
        body.update(name=f"Fixture {i}", first_air_date="2020-01-01", last_air_date="2020-01-08",
                    type="Scripted", status="Returning Series", in_production=True, number_of_seasons=1,
                    number_of_episodes=12, seasons=[dict(season_number=1, air_date="2020-01-01")],
                    last_episode_to_air=dict(air_date="2020-01-08"), next_episode_to_air=None)
    else:
        body.update(title=f"Fixture {i}", release_date="2020-01-01")
    return SimpleNamespace(content=json.dumps(body, indent=1).encode(), status_code=200, ok=True)


def collect(root, plan, get=response, wave="combined", token="fixture"):
    return batch.collect(root, plan, wave, batch.digest(plan), plan["logical_requests"][wave], token, get)[0]


def test_same_number_different_media(tmp_path):
    plan = plan_rows([row(1), dict(row(2, True), source_id="8000001", title="Fixture 1", original_language="hi")])
    for wave, path in (("combined", "/tv/8000001"), ("videos", "/movie/8000001")):
        assert collect(tmp_path, plan, wave=wave) == 1
        t = plan["waves"][wave][0]["targets"][0]
        assert t["path"] == path and t["params"]["include_video_language"] == "en,hi,null"
        batch.saved(tmp_path / wave / str(batch.identity(t)), t)


def test_local_gates(tmp_path):
    plan = plan_rows([row(1)])
    with pytest.raises(Refused, match="local block"):
        collect(tmp_path, plan, token=None)
    for approval, limit in ((batch.digest(plan), 2), ("wrong", 1)):
        with pytest.raises(Refused):
            batch.collect(tmp_path, plan, "combined", approval, limit, "fixture", response)
    assert not list(tmp_path.iterdir())


def test_offline_cli_cannot_collect(tmp_path, monkeypatch):
    root = tmp_path / "plan"
    batch.fresh(root)
    plan = plan_rows([row(1)])
    batch.write(root, "plan.json", plan)
    monkeypatch.setattr(plans, "snapshot", nullcontext)
    monkeypatch.setattr(plans, "validate_plan", lambda *args: None)
    monkeypatch.setattr(batch, "collect", lambda *args: pytest.fail("missing --live"))
    assert batch.main(["collect", "--wave", "combined", "--budget", "1", "--root", str(root),
                       "--plan-sha256", batch.digest(plan)]) == 2
    assert not (root / "combined").exists()


@pytest.mark.parametrize("fault", ["cache", "receipt", "signature", "duplicate", "incomplete", "lost"])
def test_corruption_blocks_resume(tmp_path, fault):
    plan = plan_rows([row(1)])
    assert collect(tmp_path, plan) == 1
    path = tmp_path / "combined/1"
    if fault == "cache":
        (path / "cache.json").write_bytes(b"{}")
    elif fault == "receipt":
        (path / "sidecar.json").write_bytes(b"{}")
    elif fault == "signature":
        for name in ("request.json", "sidecar.json"):
            file = path / name
            data = json.loads(file.read_bytes())
            data.get("receipt", data)["request_signature"] = "0"*64
            file.write_bytes(batch.encode(data))
        (path / "sealed.json").write_bytes(batch.encode(batch.checksums(path)))
    elif fault == "duplicate":
        (path / "another-success.json").write_bytes(b"{}")
    elif fault == "lost":
        path.rename(tmp_path / "detached")
    else:
        (path / "sealed.json").rename(path / "incomplete")
    with pytest.raises(Refused):
        collect(tmp_path, plan, get=lambda *a, **kw: pytest.fail("refetched corrupt success"))


def test_attempt_history_and_provider_failure(tmp_path):
    plan = plan_rows([row(1), row(2)])
    calls = []

    def fake(url, **kwargs):
        calls.append(url)
        if len(calls) == 2:
            return response(url, **kwargs)
        code = 429 if len(calls) == 1 else 404
        return SimpleNamespace(ok=False, content=b"{}", status_code=code, text="", headers={"Retry-After": "0"})

    with pytest.raises(Refused, match="source_not_found"):
        collect(tmp_path, plan, fake)
    assert len(calls) == 3
    assert collect(tmp_path, plan, fake) == 0 and len(calls) == 3
    record = json.loads((tmp_path / "combined/1/request.json").read_bytes())
    assert [a["status"] for a in record["attempts"]] == [429, 200]
    assert (tmp_path / "combined/2/failure.json").exists()


def test_exhaustion_and_no_extra_attempts(tmp_path):
    plan = plan_rows([row(1), row(2)])
    calls = []

    def limited(url, **kwargs):
        calls.append(int(url.split("/")[-1]) - 8000000)
        if calls[-1] == 2:
            return response(url, **kwargs)
        return SimpleNamespace(ok=False, content=b"{}", status_code=429, text="", headers={"Retry-After": "0"})

    with pytest.raises(Refused, match="rate_limited"):
        collect(tmp_path, plan, limited)
    assert len(calls) == 1 + tm.DEFAULT_MAX_RETRIES == 4
    assert batch.collect(tmp_path, plan, "combined", batch.digest(plan), 2, "fixture", limited) == (1, ["1"])
    assert batch.collect(tmp_path, plan, "combined", batch.digest(plan), 2, "fixture", limited) == (0, ["1"])
    assert calls == [1, 1, 1, 1, 2]
    print("429 transport target sequence", calls, "logical 2, retries 3")


def test_missing_video_body_is_blocked(tmp_path):
    plan = plan_rows([row(1)])

    def partial(*args, **kwargs):
        result = response(*args, **kwargs)
        body = json.loads(result.content)
        body.pop("videos")
        result.content = batch.encode(body)
        return result

    root = tmp_path / "run"
    batch.fresh(root)
    with pytest.raises(Refused, match="incomplete videos"):
        collect(root, plan, partial)
    result = batch.review(None, root, plan, "combined", batch.digest(plan), tmp_path / "out")
    group = result["groups"][0]
    assert group["status"] == "blocked" and "review_sha256" not in group
    assert (root / "combined/1/body.json").exists()


def test_visible_high_impact_differences():
    diff = batch.describe(dict(scope_changed=True, series_metadata=dict(clearings=["next_episode_air_date"],
                          regressions=["number_of_seasons"], calendar_drift=True, changes={}),
                          videos=dict(primary_action="remove", state={"source_snapshot_empty": False},
                                      rows=[dict(action="removed", proposed=None, clearings=[])])))
    assert set(diff["flags"]) == {"language change", "clearings", "regressions", "calendar_drift",
                                  "primary remove", "video deletion", "new empty snapshot"}


def test_interruption_before_response_is_held(tmp_path):
    plan = plan_rows([row(1)])

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        collect(tmp_path, plan, interrupt)
    with pytest.raises(Refused, match="interrupted"):
        collect(tmp_path, plan, interrupt)


def test_partial_group_review_and_resume(tmp_path, monkeypatch):
    plan = plan_rows([row(1), row(2)])
    root = tmp_path / "run"
    batch.fresh(root)
    original = batch.collect_one

    def interrupt(*args):
        original(*args)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(batch, "collect_one", interrupt)
        with pytest.raises(KeyboardInterrupt):
            collect(root, plan)
    result = batch.review(None, root, plan, "combined", batch.digest(plan), tmp_path / "partial")
    group = result["groups"][0]
    assert [r["status"] for r in group["targets"]] == ["waiting", "blocked"]
    assert "review_sha256" not in group
    assert collect(root, plan) == 1
    assert collect(root, plan) == 0


@pytest.fixture
def synthetic_wave(db_session):
    ids = []
    for i in range(1, 33):
        data = row(i)
        cid = db_session.scalar(text("""INSERT INTO content
            (tmdb_id, title, original_language, content_type, release_date)
            VALUES (:tmdb,:title,:language,'series','2020-01-01') RETURNING id"""),
                                dict(tmdb=int(data["source_id"]), title=data["title"], language=data["original_language"]))
        db_session.execute(text("""INSERT INTO external_ids (content_id,source_name,external_id)
                                 VALUES (:id,'tmdb',:source)"""), dict(id=cid, source=data["source_id"]))
        db_session.execute(text("""INSERT INTO content_series_metadata
            (content_id,series_status_normalized,last_refreshed_at)
            VALUES (:id,'ongoing','2020-01-01')"""), dict(id=cid))
        ids.append(cid)
    conn = db_session.connection()
    rows = plans.catalog(conn)
    other = [r["content_id"] for r in rows if r["content_id"] not in ids]
    plan = plan_rows(rows, other)
    pin = batch.digest(plan)
    plans.validate_plan(conn, plan, pin, "combined")
    return conn, plan, pin, ids


def test_synthetic_wave_and_state_drift(db_session, tmp_path, synthetic_wave):
    conn, plan, pin, ids = synthetic_wave
    root = tmp_path / "captures"
    batch.fresh(root)
    assert collect(root, plan) == 32
    assert collect(root, plan) == 0
    args = (conn, root, plan, "combined", pin)
    first = batch.review(*args, tmp_path / "first")
    again = batch.review(*args, tmp_path / "again")
    assert first == again
    assert (tmp_path / "first/index.json").read_bytes() == (tmp_path / "again/index.json").read_bytes()
    assert (tmp_path / "first/summary.md").read_bytes() == (tmp_path / "again/summary.md").read_bytes()
    assert len(first["groups"]) == 7
    assert all(g["status"] == "reviewable" for g in first["groups"])
    entries = [e for g in first["groups"] for e in g["targets"]]
    assert len(entries) == 32 and all("primary create" in e["flags"] for e in entries)
    assert "language change" in entries[0]["flags"]
    for entry in entries:
        delta = entry["differences"]
        assert delta["attempted"].tzinfo and delta["attempted"] <= delta["collected"]
    print("Synthetic 32-title review", batch.digest(first), "group sizes",
          [len(g["targets"]) for g in first["groups"]], "resume requests 0, byte-identical indexes")
    assert not conn.scalar(text("SELECT count(*) FROM content_videos WHERE content_id=:id"), {"id": ids[0]})
    db_session.execute(text("UPDATE content SET status='changed' WHERE id=:id"), {"id": ids[0]})
    with pytest.raises(Refused, match="database changed"):
        plans.validate_plan(conn, plan, pin, "combined")


@pytest.mark.parametrize("case", ["first", "last", "malformed_failure", "missing_videos", "wrong_id"])
def test_recovery_regression(tmp_path, case):
    root = tmp_path / "run"
    batch.fresh(root)
    plan = plan_rows([row(1), row(2)])
    batch.write(root, "plan.json", plan)
    calls = []

    def counted(url, **kwargs):
        calls.append(int(url.split("/")[-1]) - 8000000)
        result = response(url, **kwargs)
        if calls == [1]:
            if case == "malformed_failure":
                return SimpleNamespace(ok=False, content=b"{}", status_code=404, text="", headers={})
            body = json.loads(result.content)
            if case == "missing_videos":
                del body["videos"]
            elif case == "wrong_id":
                body["id"] += 1
            result.content = batch.encode(body)
        return result

    if case in ("first", "last"):
        assert collect(root, plan, counted) == 2
        lost = "1" if case == "first" else "2"
        for name in (lost, lost + ".claim"):
            (root / "combined" / name).rename(tmp_path / name)
    else:
        with pytest.raises(Refused):
            collect(root, plan, counted)
        assert calls == [1]
        if case == "malformed_failure":
            (root / "combined/1/failure.json").write_bytes(b"{")
    before = list(calls)
    try:
        outcome = collect(root, plan, counted)
    except Refused:
        outcome = "blocked"
    print("Recovery", case, "initial", before, "after resume", calls, "outcome", outcome)
    if case in ("missing_videos", "wrong_id"):
        assert (outcome, calls) == (1, [1, 2])
        assert collect(root, plan, counted) == 0 and calls == [1, 2]
    else:
        assert (outcome, calls) == ("blocked", before)


def test_rejected_cli_recovery(synthetic_wave, tmp_path, monkeypatch):
    conn, plan, pin, ids = synthetic_wave
    root = tmp_path / "captures"
    batch.fresh(root)
    batch.write(root, "plan.json", plan)
    calls = []

    def fake(url, **kwargs):
        result = response(url, **kwargs)
        calls.append(url.split("/")[-1])
        if len(calls) == 1:
            obj = json.loads(result.content)
            del obj["videos"]
            result.content = batch.encode(obj)
        return result

    monkeypatch.setattr(plans, "snapshot", lambda: nullcontext(conn))
    monkeypatch.setattr(tm.requests, "get", fake)
    monkeypatch.setenv(tm.TOKEN_ENV_VAR, "fixture")
    common = ["--root", str(root), "--plan-sha256", pin, "--wave", "combined"]
    command = ["collect", "--live", "--budget", "32", *common]
    with (root / "plan.json").open("rb") as lock:
        batch.fcntl.flock(lock, batch.fcntl.LOCK_EX | batch.fcntl.LOCK_NB)
        assert batch.main(command) == 2 and not calls
    assert batch.main(command + ["--resume"]) == 2 and not calls
    assert batch.main(command) == 2 and len(calls) == 1
    first = root / "combined" / str(ids[0])
    original = (first / "body.json").read_bytes()
    assert "videos" not in json.loads(original)
    assert not (first / "request.json").exists()
    assert batch.main(command) == 2 and len(calls) == 1
    assert batch.main(command + ["--resume"]) == 1
    assert len(calls) == len(set(calls)) == 32
    assert batch.main(command + ["--resume"]) == 1 and len(calls) == 32
    assert original == (first / "body.json").read_bytes()
    for name in ("first", "again"):
        assert batch.main(["review", *common, "--output", str(tmp_path / name)]) == 1
    for name in ("summary.md", "index.json"):
        assert (tmp_path / "first" / name).read_bytes() == (tmp_path / "again" / name).read_bytes()
    groups = json.loads((tmp_path / "first/index.json").read_bytes())["groups"]
    assert [g["status"] for g in groups] == ["blocked"] + ["reviewable"] * 6
    assert "review_sha256" not in groups[0] and not (tmp_path / "first/combined-001.json").exists()
    assert [e["status"] for e in groups[0]["targets"]] == ["blocked"] + ["waiting"] * 4
    assert all(e["planner_selected"] and not e["application_eligible"]
               for g in groups for e in g["targets"])
    assert all(g["review_sha256"] for g in groups[1:])
    summary = (tmp_path / "first/summary.md").read_text()
    assert "spent: incomplete videos body" in summary and "No group approval" in summary
    print("Rejected wave: first 1, resume 31, repeat 0, unique 32, review 1, groups blocked 1 complete 6")


@pytest.mark.parametrize("fault", ["missing", "start", "end", "conflict", "reason", "signature",
                                    "chronology", "retry_limit", "unexpected", "claim", "body"])
def test_failure_history_must_be_verified(tmp_path, fault):
    plan = plan_rows([row(1), row(2)])
    calls = []

    def fail(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(ok=False, content=b"{}", status_code=404, text="private", headers={})

    with pytest.raises(Refused, match="source_not_found"):
        collect(tmp_path, plan, fail)
    path = tmp_path / "combined/1"
    failure = path / "failure.json"
    assert b"private" not in failure.read_bytes()
    if fault == "missing":
        failure.rename(tmp_path / "moved")
    elif fault in ("start", "end"):
        (path / f"{fault}-1.json").write_bytes(b"{}")
    elif fault == "claim":
        (path.parent / "1.claim").write_bytes(b"changed")
    elif fault in ("conflict", "unexpected", "body"):
        batch.write(path, {"conflict": "request.json", "unexpected": "extra", "body": "body.json"}[fault], {})
    else:
        data = json.loads(failure.read_bytes())
        attempt = data["attempts"][0]
        if fault == "reason":
            data["reason"] = "rate_limited"
        elif fault == "signature":
            attempt["signature"] = "0" * 64
        elif fault == "chronology":
            attempt["end"] = NOW.isoformat()
        else:
            data["attempts"] *= 5
        failure.write_bytes(batch.encode(data))
        (path / "end-1.json").write_bytes(batch.encode(attempt))
        # Even if local checksums are regenerated, verify the semantic checks independently.
        (path / "sealed.json").write_bytes(batch.encode(batch.checksums(path)))
        with pytest.raises(Refused):
            batch.saved(path, plan["waves"]["combined"][0]["targets"][0])
    with pytest.raises(Refused):
        collect(tmp_path, plan, fail)
    assert len(calls) == 1


@pytest.mark.parametrize("cut", ["reserve", "start-1.json", "body.json", "sealed.json"])
def test_interrupted_slot_is_spent(tmp_path, monkeypatch, cut):
    plan = plan_rows([row(1), row(2)])
    calls = []
    write = batch.write

    def fake(url, **kwargs):
        calls.append(url)
        return response(url, **kwargs)

    def interrupt(root, name, data):
        if cut == "reserve" and name.endswith(".claim"):
            raise KeyboardInterrupt
        write(root, name, data)
        if name == cut:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(batch, "write", interrupt)
        with pytest.raises(KeyboardInterrupt):
            collect(tmp_path, plan, fake)
    with pytest.raises(Refused, match="interrupted"):
        collect(tmp_path, plan, fake)
    assert len(calls) == int(cut in ("body.json", "sealed.json"))


@pytest.mark.parametrize("damage", ["partial", "duplicate", "lost_tail", "gap", "wrong_header"])
def test_wave_record_damage(tmp_path, damage):
    plan = plan_rows([row(1), row(2)])
    assert collect(tmp_path, plan) == 2
    for parent, name in batch.ledgers(tmp_path / "combined"):
        log = parent / name
        lines = log.read_bytes().splitlines(keepends=True)
        if damage == "partial":
            log.write_bytes(b"".join(lines)[:-1])
            break
        if damage == "duplicate":
            lines[3:] = lines[1:3]
        elif damage == "lost_tail":
            lines = lines[:-2]
        elif damage == "gap":
            del lines[1:3]
        else:
            lines[0] = b"{}\n"
        log.write_bytes(b"".join(lines))
    with pytest.raises(Refused):
        collect(tmp_path, plan, lambda *a, **kw: pytest.fail("spent request repeated"))


def test_redirect_stays_spent_and_empty_is_complete(tmp_path):
    plan = plan_rows([row(1), row(2)])
    calls = []

    def fake(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(url)
        if len(calls) == 1:
            return SimpleNamespace(ok=True, content=b"redirect", status_code=302)
        result = response(url, **kwargs)
        body = json.loads(result.content)
        body["videos"]["results"] = []
        result.content = batch.encode(body)
        return result

    with pytest.raises(Refused, match="provider_request_error"):
        collect(tmp_path, plan, fake)
    assert collect(tmp_path, plan, fake) == 1 and len(calls) == 2
    reason, capture = batch.saved(tmp_path / "combined/2", plan["waves"]["combined"][0]["targets"][1])
    assert reason is None and json.loads(capture[3])["videos"] == {"results": []}
    assert collect(tmp_path, plan, fake) == 0 and len(calls) == 2
