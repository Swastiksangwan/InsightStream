"""Plan offline by default. Collect only an approved wave, or review saved evidence. No apply."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import os
import re
from pathlib import Path
import sys
from types import SimpleNamespace

from sqlalchemy import text

from analytics.scripts.refresh import isolated_evidence as ev
from analytics.scripts.refresh import refresh_batch_plan as plans
from analytics.scripts.refresh import replay_content_refresh as replay
from analytics.scripts.refresh.isolated_evidence import Refused, require, tm

digest = replay.digest
MAX_COMBINED = 32
PILOTS = {84, 167, 193, 203, 3962}


def encode(data):
    return (ev.canonical(data) + "\n").encode()


def write(root, name, data):
    with (root / name).open("xb") as out:
        out.write(data if isinstance(data, bytes) else encode(data))
        out.flush()
        os.fsync(out.fileno())


def fresh(path):
    ev.private_directory(path.parent)
    path.mkdir(mode=0o700)


def now():
    return datetime.now(timezone.utc).isoformat()


def identity(target):
    return target["item"]["content_id"]


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def ledgers(directory):
    return ((directory.parent, directory.name + ".started"), (directory, "requests.log"))


def append_event(directory, event):
    """Under the plan lock, persist both copies before crossing a request boundary."""
    for root, name in ledgers(directory):
        fd = os.open(root / name, os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "ab") as stream:
            stream.write(encode(event))
            stream.flush()
            os.fsync(stream.fileno())


def journal(root, wave, approved, targets, *, create=False):
    """Return the ordered prefix of spent slots. Never infer a budget from capture paths."""
    directory = root / wave
    ordered = [digest(t) for t in targets]
    require(len({identity(t) for t in targets}) == len(targets), "duplicate targets")
    header = encode(dict(plan=approved, wave=wave, order=ordered))
    if not os.path.lexists(directory):
        require(not os.path.lexists(root / (wave + ".started")), "missing wave directory")
        if not create:
            return directory, set()
        fresh(directory)
        write(directory, "plan.sha256", approved.encode())
        for parent, name in ledgers(directory):
            write(parent, name, header)
        sync_directory(directory)
        sync_directory(root)
    ev.private_directory(directory)
    require(ev.read_member(directory, "plan.sha256") == approved.encode(), "journal plan mismatch")
    outer, inner = [ev.read_member(parent, name) for parent, name in ledgers(directory)]
    require(outer == inner and outer.startswith(header), "interrupted or changed wave journal")
    lines = outer[len(header):].splitlines(keepends=True)
    require(len(lines) % 2 == 0 and len(lines) <= 2 * len(targets), "interrupted reservation")
    expected = {"plan.sha256", "requests.log"}
    spent = set()
    for pos in range(len(lines) // 2):
        cid = str(identity(targets[pos]))
        require(lines[2*pos] == encode(dict(reserve=ordered[pos])), "out of order reservation")
        path = directory / cid
        require(path.exists() and (directory / (cid + ".claim")).exists()
                and (path / "sealed.json").exists(), "interrupted or missing reservation")
        ev.private_directory(path)
        require(ev.read_member(directory, cid + ".claim") == ordered[pos].encode(), "changed claim")
        seal = sha256(ev.read_member(path, "sealed.json")).hexdigest()
        require(lines[2*pos+1] == encode(dict(sealed=seal)), "changed outcome seal")
        spent.add(cid)
        expected.update((cid, cid + ".claim"))
    require({p.name for p in directory.iterdir()} == expected, "unexpected or missing reservation")
    return directory, spent


def collect_one(directory, target, token, get):
    """Use production retry/backoff. Record sanitized transport outcomes, never headers or errors."""
    fresh(directory)
    sync_directory(directory.parent)
    write(directory, "reserved.json", dict(target=digest(target), reserved=now()))
    attempts = []

    def measured(url, **kwargs):
        number = len(attempts) + 1
        require(number <= tm.DEFAULT_MAX_RETRIES + 1, "transport budget exceeded")
        attempt = dict(number=number, time=now(), signature=target["signature"])
        write(directory, f"start-{number}.json", attempt)
        attempts.append(attempt)
        try:
            response = get(url, allow_redirects=False, **kwargs)
        except tm.RequestException:
            attempt.update(end=now(), status=None)
            write(directory, f"end-{number}.json", attempt)
            raise
        body = response.content
        attempt.update(end=now(), status=response.status_code, original_sha256=sha256(body).hexdigest())
        if response.status_code == 200:
            write(directory, "body.json", body)
        write(directory, f"end-{number}.json", attempt)
        return response

    try:
        tm.fetch_tmdb_json(target["path"], token, target["params"], request_get=measured,
                           response_decoder=lambda response: ev.strict_json(response.content))
    except tm.TmdbFetchError:
        # Never persist exception text. Derive the terminal classification from
        # the recorded transport and body, including on subsequent revalidation.
        if not attempts:
            raise Refused("local transport unavailable") from None
    reason, files = outcome(directory, target, attempts)
    for name, data in files.items():
        write(directory, name, data)
    seal = encode(checksums(directory))
    write(directory, "sealed.json", seal)
    sync_directory(directory)
    append_event(directory.parent, dict(sealed=sha256(seal).hexdigest()))
    return reason


def checksums(directory):
    return {p.name: sha256(ev.read_member(directory, p.name)).hexdigest()
            for p in directory.iterdir() if p.name != "sealed.json"}


def classify(directory, target, attempts):
    """Build replay inputs only from the verified terminal response."""
    terminal = attempts[-1]
    status = terminal["status"]
    if status != 200:
        if status in tm.RETRYABLE_STATUS_CODES | {None}:
            require(len(attempts) == tm.DEFAULT_MAX_RETRIES + 1, "premature retry termination")
            return {None: "network_transient", 429: "rate_limited"}.get(status, "provider_server_error"), {}
        return {404: "source_not_found"}.get(status, "provider_request_error"), {}

    body = ev.read_member(directory, "body.json")
    require(sha256(body).hexdigest() == terminal["original_sha256"], "response hash mismatch")
    try:
        details = ev.strict_json(body)
    except ValueError:
        return "invalid JSON response", {}
    if not isinstance(details, dict):
        return "invalid details body", {}
    cache = encode(details)
    receipt = dict(source="tmdb", request_path=target["path"], request_parameters=target["params"],
                   request_signature=target["signature"], response_status=200,
                   response_sha256=sha256(cache).hexdigest(), fetched_at=terminal["end"])
    request = dict(content_id=identity(target), path=target["path"], params=target["params"],
                   attempts=attempts, outcome="fetched", receipt=receipt, retry_count=len(attempts)-1)
    files = {"cache.json": cache, "sidecar.json": encode(receipt), "request.json": encode(request)}
    names = dict(request="request.json", body="body.json", cache="cache.json", receipt="sidecar.json")
    try:
        ev.capture(dict(target, files=names), {**files, "body.json": body}.__getitem__)
    except (KeyError, Refused, TypeError):
        return "response identity or receipt mismatch", {}
    videos = details.get("videos")
    if not (isinstance(videos, dict) and set(videos) == {"results"} and isinstance(videos["results"], list)):
        return "incomplete videos body", {}
    return None, files


def outcome(directory, target, attempts):
    """Replay exact local evidence checks for both positive and negative receipts."""
    def read(name):
        return ev.read_member(directory, name)

    require(target["signature"] == tm.build_request_signature(target["path"], target["params"]),
            "changed request signature")
    reserved = ev.strict_json(read("reserved.json"))
    require(read("reserved.json") == encode(dict(target=digest(target), reserved=reserved["reserved"])),
            "changed reservation")
    previous = ev.timestamp(reserved["reserved"])
    require(isinstance(attempts, list) and 1 <= len(attempts) <= tm.DEFAULT_MAX_RETRIES + 1,
            "invalid attempt count")
    for number, attempt in enumerate(attempts, 1):
        start = dict(number=number, time=attempt["time"], signature=target["signature"])
        status = attempt["status"]
        end = dict(start, status=status, end=attempt["end"])
        if status is not None:
            require(type(status) is int and 100 <= status <= 599
                    and re.fullmatch("[0-9a-f]{64}", attempt["original_sha256"]), "invalid HTTP record")
            end.update(original_sha256=attempt["original_sha256"])
        require(encode(attempt) == read(f"end-{number}.json") == encode(end)
                and read(f"start-{number}.json") == encode(start)
                and (number == len(attempts) or status in tm.RETRYABLE_STATUS_CODES | {None}),
                "invalid retry history")
        instant = ev.timestamp(attempt["end"])
        require(previous <= ev.timestamp(attempt["time"]) <= instant <= datetime.now(timezone.utc),
                "invalid attempt order")
        previous = instant
    reason, files = classify(directory, target, attempts)
    if reason:
        files["failure.json"] = encode(dict(reason=reason, attempts=attempts, target=digest(target)))
    return reason, files


def saved(directory, target):
    """A validated terminal failure is spent. Any other inconsistency stops collection."""
    ev.private_directory(directory)
    require(ev.read_member(directory, "sealed.json") == encode(checksums(directory)),
            "changed or duplicate evidence")
    name = "failure.json" if (directory / "failure.json").exists() else "request.json"
    attempts = ev.strict_json(ev.read_member(directory, name))["attempts"]
    reason, files = outcome(directory, target, attempts)
    expected = set(files) | {"reserved.json", "sealed.json"}
    for number in range(1, len(attempts)+1):
        expected.update((f"start-{number}.json", f"end-{number}.json"))
    if attempts[-1]["status"] == 200:
        expected.add("body.json")
    require({p.name for p in directory.iterdir()} == expected and
            all(ev.read_member(directory, name) == data for name, data in files.items()),
            "inconsistent terminal evidence")
    if reason:
        return reason, None
    return None, (target["item"], target["prior_languages"], files["request.json"],
                  ev.read_member(directory, "body.json"), files["cache.json"], files["sidecar.json"])


def collect(root, plan, wave, approved, budget, token, get):
    groups = plan["waves"][wave]
    targets = [t for group in groups for t in group["targets"]]
    require(digest(plan) == approved and 0 < len(targets) == budget == plan["logical_requests"][wave],
            "exact positive wave budget and approved plan digest required")
    require(token and token.strip() == token and not any(c.isspace() for c in token),
            "local block: missing or invalid TMDb credential")
    require(get is not None, "local block: HTTP transport unavailable")
    directory, spent = journal(root, wave, approved, targets, create=True)
    failed = []
    for target in targets[:len(spent)]:
        name = str(identity(target))
        reason, _ = saved(directory / name, target)
        if reason:
            failed.append(name)
    pending = targets[len(spent):]
    for target in pending:
        path = directory / str(identity(target))
        append_event(directory, dict(reserve=digest(target)))
        write(directory, path.name + ".claim", digest(target).encode())
        failure = collect_one(path, target, token, get)
        saved(path, target)
        require(not failure, f"collection stopped at {path.name}: {failure}; review saved evidence")
    return len(pending), failed


def describe(target):
    video = target.get("videos")
    series = target.get("series_metadata")
    flags = []
    if target["scope_changed"]:
        flags.append("language change")
    if series:
        if series.get("pending") and not any(series["changes"].values()):
            flags.append("series state only")
        for key in ("clearings", "regressions", "calendar_drift"):
            if series[key]:
                flags.append(key)
    counts = Counter()
    if video:
        counts.update(r["action"] for r in video["rows"])
        if video.get("pending") and not (counts["added"] or counts["removed"] or counts["updated"]
                                         or video["primary_action"] != "unchanged"):
            flags.append("video state only")
        if video["primary_action"] != "unchanged":
            flags.append("primary " + video["primary_action"])
        if counts["removed"]:
            flags.append("video deletion")
        if any(r["clearings"] for r in video["rows"]):
            flags.append("video clearings")
        if not video["state"].get("source_snapshot_empty") and not any(
                r["proposed"] for r in video["rows"]):
            flags.append("new empty snapshot")
    return dict(flags=flags, video_counts=dict(counts),
                changes=series["changes"] if series else {}, differences=target)


def prepare(conn, directory, targets, captures):
    pin = ev.package_captures(directory, captures)
    args = SimpleNamespace(database=conn.engine.url.database, source=directory, manifest="SHA256SUMS",
                           manifest_sha256=pin, target=[f"{identity(t)}:" + ",".join(t["item"]["refresh_scopes"])
                                                       for t in targets])
    result, _ = replay.prepare(conn, args)
    return pin, result


def wave_ready(plan, wave, database):
    groups = plan["waves"][wave]
    items = [t["item"] for g in groups for t in g["targets"]]
    ids = {i["content_id"] for i in items}
    return (wave == "combined" and 0 < len(ids) == len(items) <= MAX_COMBINED
            and len(ids) == plan["logical_requests"][wave]
            and all(1 <= len(g["targets"]) <= 5 for g in groups)
            and all(i["content_type"] == "series" and i["refresh_scopes"] == ["series_metadata", "videos"]
                    for i in items)
            and not ids.intersection(plan["hold"])
            and (database != replay.DEVELOPMENT or set(plan["hold"]) == PILOTS)
            and not any("series_metadata" in b["item"]["refresh_scopes"]
                        and b["reason"] != "held for review" for b in plan["blocked"]))


def review(conn, root, plan, wave, approved, output):
    """Never drop a failed target or turn a partial group into an approvable subset."""
    require(digest(plan) == approved, "changed plan")
    targets = [t for group in plan["waves"][wave] for t in group["targets"]]
    directory, spent = journal(root, wave, approved, targets)
    fresh(output)
    database = conn.engine.url.database if conn is not None else None
    index = dict(plan_sha256=approved, wave=wave, groups=[], exclusions=plan["blocked"],
                 database=database, synthetic=database != replay.DEVELOPMENT, implementation=plan["code"])
    for group in plan["waves"][wave]:
        name = group["group"]
        entries = []
        captures = []
        for t in group["targets"]:
            cid = identity(t)
            entry = dict(content_id=cid, item=t["item"], planner_selected=True, status="blocked",
                         request=t["params"], prior_languages=t["prior_languages"])
            entries.append(entry)
            try:
                require(str(cid) in spent, "not collected")
                reason, capture = saved(directory / str(cid), t)
                if reason:
                    raise Refused("spent: " + reason)
                captures.append(capture)
            except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
                entry["exception"] = str(exc) if isinstance(exc, Refused) else type(exc).__name__
        record = dict(group=name, targets=entries, status="blocked", group_sha256=digest(group))
        index["groups"].append(record)
        if len(captures) != len(entries):
            for e in entries:
                if "exception" not in e:
                    e.update(status="waiting", exception="incomplete group")
            continue
        try:
            pin, result = prepare(conn, output / name, group["targets"], captures)
            by_id = {r["content_id"]: r for r in result["review"]["targets"]}
            for e in entries:
                diff = describe(by_id[e["content_id"]])
                e.update(diff, status="blocked" if "calendar_drift" in diff["flags"] else "reviewable")
            write(output, name + ".json", result)
            record.update(manifest_sha256=pin)
            if all(e["status"] == "reviewable" for e in entries):
                record.update(status="reviewable", review_sha256=result["approval_sha256"])
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            for e in entries:
                e.update(status="blocked", exception=str(exc) if isinstance(exc, Refused) else type(exc).__name__)
    index["ready_for_approval"] = (database == plan["database"] and wave_ready(plan, wave, database)
                                   and all(g["status"] == "reviewable" for g in index["groups"])
                                   and all(e["differences"][k]["pending"] for g in index["groups"]
                                           for e in g["targets"] for k in e["item"]["refresh_scopes"]))
    for group in index["groups"]:
        for entry in group["targets"]:
            entry["application_eligible"] = index["ready_for_approval"]
    write(output, "index.json", index)
    write(output, "summary.md", summary(index))
    return index


def summary(index):
    label = "SYNTHETIC FIXTURE" if index["synthetic"] else index["database"]
    decision = "Eligible for independent approval" if index["ready_for_approval"] else "Application blocked"
    lines = [f"# {index['wave']} offline review — {label}", "", decision, "",
             f"Plan SHA-256 {index['plan_sha256']}", "", f"Index SHA-256 {digest(index)}", ""]
    for g in index["groups"]:
        lines += [f"## {g['group']} — {g['status']}", g.get("review_sha256", "No group approval"), ""]
        for e in g["targets"]:
            item = e["item"]
            label = ", ".join(e.get("flags", [])) or e.get("exception", "")
            lines.append(f"- {identity(e)} {item['title']} ({', '.join(item['refresh_scopes'])}) "
                         f"**{e['status']} {label}** {ev.canonical(e.get('changes', {}))} "
                         f"videos {ev.canonical(e.get('video_counts', {}))}")
            if "differences" in e:
                delta = e["differences"]
                video = delta["videos"]
                if delta["scope_changed"]:
                    lines.append(f"  - Languages {delta['prior_languages']} → {delta['languages']}")
                if video["primary_action"] != "unchanged":
                    lines.append(f"  - Primary {ev.canonical(video['primary_before'])} → "
                                 f"{ev.canonical(video['primary_after'])}")
                for r in video["rows"]:
                    if r["action"] != "unchanged":
                        lines.append(f"  - {r['action']} {'/'.join(r['identity'])} {' '.join(r['fields'])}")
    for block in index["exclusions"]:
        lines.append(f"- Held {identity(block)} — {block['reason']}")
    return ("\n".join(lines) + "\n").encode()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("mode", nargs="?", default="plan", choices=("plan", "collect", "review"))
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--hold-id", action="append", type=int, default=[])
    parser.add_argument("--group-size", type=int, default=5)
    parser.add_argument("--wave", choices=("combined", "videos"))
    parser.add_argument("--plan-sha256")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--budget", type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    root = args.root
    os.umask(0o077)
    try:
        require(not args.resume or args.mode == "collect", "resume requires collect")
        if args.mode == "plan":
            require(not any((args.wave, args.plan_sha256, args.live, args.budget is not None, args.output)),
                    "unexpected options for plan")
            with plans.snapshot() as conn:
                instant = conn.scalar(text("SELECT transaction_timestamp()")).astimezone(timezone.utc)
                plan = plans.make_plan(plans.catalog(conn), instant, args.hold_id, plans.historical_scope,
                                       args.group_size)
            fresh(root)
            write(root, "plan.json", plan)
            print(ev.canonical(dict(plan_sha256=digest(plan), logical_requests=plan["logical_requests"],
                                    blocked=len(plan["blocked"]), reference=plan["reference"])))
            return 0
        require(args.wave and args.plan_sha256 and not args.hold_id and args.group_size == 5,
                "use the approved plan and explicit wave")
        ev.private_directory(root)
        with os.fdopen(os.open(root / "plan.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Refused("plan is locked by another operation") from None
            plan = ev.strict_json(ev.read_member(root, "plan.json"))
            with plans.snapshot() as conn:
                plans.validate_plan(conn, plan, args.plan_sha256, args.wave)
                if args.mode == "review":
                    require(args.output and not args.live and args.budget is None
                            and root not in args.output.parents, "use a separate new review directory")
                    result = review(conn, root, plan, args.wave, args.plan_sha256, args.output)
                    print("Index SHA-256", digest(result))
                    if result["ready_for_approval"]:
                        print("Wave review digest for independent approval", digest(result))
                    elif args.wave == "combined":
                        return 1
                    return int(any(g["status"] != "reviewable" for g in result["groups"]))
            require(args.live and not args.output, "collection requires explicit --live")
            started = os.path.lexists(root / (args.wave + ".started")) or os.path.lexists(root / args.wave)
            require(args.resume == started, "use --resume only for an existing wave")
            token = os.environ.get(tm.TOKEN_ENV_VAR)
            count, failures = collect(root, plan, args.wave, args.plan_sha256, args.budget, token,
                                      tm.requests.get if tm.requests else None)
            print("New requests", count, "prior failed reservations", failures)
            return int(bool(failures))
    except Exception as exc:
        print("Stopped:", str(exc) if isinstance(exc, Refused) else type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
