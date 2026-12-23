"""Read the pinned, per-title capture format. No cache or network fallback."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace
import re
import stat

from analytics.scripts.common.paths import REPO_ROOT
from analytics.scripts.ingestion import fetch_tmdb_sample as tm


class Refused(ValueError):
    """Messages must be safe for the operator, even with untrusted evidence."""


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)


def strict_json(data):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON key")
        return result

    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    canonical(value)  # reject non-finite numbers
    return value


def private_directory(root):
    require(root.is_absolute() and root.resolve(strict=True) == root and root.is_dir()
            and root != REPO_ROOT and REPO_ROOT not in root.parents
            and not root.stat().st_mode & 0o077, "expected private absolute directory outside checkout")


def validate_path(name):
    require(all(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", p) for p in name.split("/")),
            "invalid member path")


def read_member(root, name):
    validate_path(name)
    parts = name.split("/")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                               dir_fd=fd), "rb") as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "expected regular private file")
            return stream.read()
    finally:
        os.close(fd)


def parse_targets(values):
    targets = {}
    for value in values:
        ident, domains = value.split(":")
        require(re.fullmatch("[1-9][0-9]*", ident) and int(ident) not in targets
                and domains in ("series_metadata", "videos", "series_metadata,videos"),
                "invalid or duplicate target")
        targets[int(ident)] = domains.split(",")
    require(1 <= len(targets) <= 5, "expected one to five explicit targets")
    return targets


def timestamp(value):
    normalized = tm.normalize_aware_iso_timestamp(value)
    require(normalized, "expected aware source timestamp")
    return datetime.fromisoformat(normalized)


@dataclass(frozen=True)
class Capture:
    item: dict
    details: dict
    languages: tuple
    prior_languages: list
    attempted: datetime
    collected: datetime
    signature: str
    hashes: dict

    @property
    def provenance(self):
        return dict(status="reused", timestamp_origin="sidecar",
                    source_fetched_at=self.collected.isoformat(), request_signature=self.signature)


def capture(target, member):
    item = target["item"]
    cid, tid = item["content_id"], item["tmdb_id"]
    kind = item["content_type"]
    require(kind in ("movie", "series") and re.fullmatch("[1-9][0-9]*", tid)
            and (kind == "series" or item["refresh_scopes"] == ["videos"]), "invalid media or scope")
    media = "tv" if kind == "series" else "movie"
    path = f"/{media}/{tid}"
    stem = f"{cid}/{media}_{tid}_details"
    files = target.get("files", dict(request=f"{cid}/request.json", body=f"{cid}/http-body.json",
                                     cache=stem + ".json", receipt=stem + ".meta.json"))
    require(set(files) == {"request", "body", "cache", "receipt"}, "unexpected evidence roles")
    hashes, values = {}, {}
    for role, name in files.items():
        data = member(name)
        hashes[role] = sha256(data).hexdigest()
        values[role] = strict_json(data)
    request, receipt = values["request"], values["receipt"]
    details = values["cache"]
    require(canonical(values["body"]) == canonical(details), "body/cache disagreement")
    require(type(details["id"]) is int and details["id"] == int(tid)
            and ("name" in details) == (media == "tv") and ("title" in details) == (media == "movie")
            and details.get("name" if media == "tv" else "title") == item["title"]
            and details["original_language"] == item["original_language"]
            and re.fullmatch("[a-z]{2}", item["original_language"])
            and details.get("media_type", media) == media, "response identity mismatch")
    languages = tm.merge_video_languages("en-US", item["original_language"], "en,null")
    prior = target["prior_languages"]
    require(isinstance(prior, list) and len(set(prior)) == len(prior) and set(prior) <= set(languages),
            "narrower video scope")
    params = dict(language="en-US", append_to_response="videos", include_video_language=",".join(languages))
    signature = tm.build_request_signature(path, params)
    attempt = request["attempts"][-1]
    require(type(request["content_id"]) is int and request["content_id"] == cid
            and request["outcome"] == "fetched" and receipt["source"] == "tmdb"
            and canonical(request["receipt"]) == canonical(receipt)
            and target["path"] == request["path"] == receipt["request_path"] == path
            and target["params"] == request["params"] == receipt["request_parameters"] == params
            and attempt["signature"] == receipt["request_signature"] == signature
            and attempt["status"] == receipt["response_status"] == 200
            and attempt["original_sha256"] == hashes["body"]
            and receipt["response_sha256"] == hashes["cache"], "invalid receipt, scope or response hash")
    started, collected = timestamp(attempt["time"]), timestamp(receipt["fetched_at"])
    require(started <= timestamp(attempt["end"]) <= collected <= datetime.now(timezone.utc),
            "invalid collection chronology")
    return Capture(item, details, languages, sorted(prior), started, collected, signature, hashes)


def load(args):
    root = args.source
    private_directory(root)
    requested = parse_targets(args.target)
    manifest = read_member(root, args.manifest)
    require(sha256(manifest).hexdigest() == args.manifest_sha256, "manifest digest mismatch")
    members = {}
    for line in manifest.decode("ascii").splitlines():
        checksum, name = line.split("  ")
        require(re.fullmatch("[0-9a-f]{64}", checksum) and name not in members
                and name != args.manifest, "invalid or duplicate manifest entry")
        validate_path(name)
        members[name] = checksum

    used = set()

    def member(name):
        require(name in members and name not in used, "unlisted or reused input")
        used.add(name)
        data = read_member(root, name)
        require(sha256(data).hexdigest() == members[name], "input checksum mismatch")
        return data

    plan = strict_json(member("plan.json"))
    result = {}
    for target in plan["targets"]:
        item = target["item"]
        cid = item["content_id"]
        require(type(cid) is int and cid in requested and cid not in result
                and requested[cid] == item["refresh_scopes"], "plan scope mismatch")
        result[cid] = capture(target, member)
    require(result.keys() == requested.keys(), "incomplete target set")
    return [result[key] for key in sorted(result)]


def package_captures(destination, captures):
    """Seal already collected (item, previous languages, request, raw, cache, sidecar) tuples.

    The last four entries are original bytes. Never regenerate a receipt or source time.
    A failed package is incomplete and must be abandoned under its unique name.
    """
    private_directory(destination.parent)
    destination.mkdir(mode=0o700)
    targets, scopes, lines = [], [], []

    def save(name, data):
        with (destination / name).open("xb") as f:
            f.write(data)
        lines.append(f"{sha256(data).hexdigest()}  {name}\n")

    for item, previous, request, body, cache, sidecar in captures:
        cid, tid = item["content_id"], item["tmdb_id"]
        require(type(cid) is int and re.fullmatch("[1-9][0-9]*", tid), "invalid identity")
        scopes.append(f"{cid}:" + ",".join(item["refresh_scopes"]))
        parse_targets(scopes)
        media = "tv" if item["content_type"] == "series" else "movie"
        info = strict_json(request)
        targets.append(dict(item=item, prior_languages=previous, path=info["path"], params=info["params"]))
        (destination / str(cid)).mkdir(mode=0o700)
        save(f"{cid}/request.json", request)
        save(f"{cid}/http-body.json", body)
        save(f"{cid}/{media}_{tid}_details.json", cache)
        save(f"{cid}/{media}_{tid}_details.meta.json", sidecar)
    save("plan.json", canonical({"targets": targets}).encode())
    manifest = "".join(sorted(lines)).encode()
    save("SHA256SUMS", manifest)
    checksum = sha256(manifest).hexdigest()
    load(SimpleNamespace(source=destination, manifest="SHA256SUMS", manifest_sha256=checksum, target=scopes))
    return checksum
