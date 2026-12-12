"""Strict, pure TMDb watch-provider snapshot validation. No network or database IO."""

from datetime import datetime, timezone
import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

from analytics.scripts.ingestion.fetch_tmdb_sample import build_request_signature, RETRYABLE_STATUS_CODES
from analytics.scripts.ingestion.fetch_tmdb_availability_certification import AVAILABILITY_TYPE_MAP as GROUPS


FORMAT = "insightstream-availability-snapshot-v2"
SUPPORTED_REGIONS = {"IN", "US"}


class SnapshotError(ValueError):
    """A local validation failure must never authorize offer removal."""


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed > datetime.now(timezone.utc):
            raise ValueError()
        return parsed.astimezone(timezone.utc)
    except (TypeError, AttributeError, ValueError):
        raise SnapshotError("Missing, future, or timezone-naive source timestamp") from None


def identity(item):
    if not isinstance(item, dict):
        raise SnapshotError("Snapshot root must be an object")
    if item.get("format") != FORMAT or item.get("source_name") != "tmdb":
        raise SnapshotError("Unknown snapshot format/source")
    if any(type(item.get(key)) is not int or item[key] <= 0 for key in ("content_id", "tmdb_id")):
        raise SnapshotError("Positive canonical content/TMDb identifiers are required")
    if item.get("content_type") not in {"movie", "series"}:
        raise SnapshotError("Movie/TV namespace is required")
    if item.get("region_code") not in SUPPORTED_REGIONS:
        raise SnapshotError("Requested region must be explicitly supported: IN or US")
    media = "movie" if item["content_type"] == "movie" else "tv"
    return f"/{media}/{item['tmdb_id']}/watch/providers"


def source_link(value, item):
    if not isinstance(value, str):
        raise SnapshotError("Missing TMDb regional attribution link")
    url = urlsplit(value)
    media = "movie" if item["content_type"] == "movie" else "tv"
    path = rf"/{media}/{item['tmdb_id']}(?:-[A-Za-z0-9-]+)?/watch"
    if (url.scheme != "https" or url.netloc not in {"www.themoviedb.org", "themoviedb.org"}
            or not re.fullmatch(path, url.path) or url.fragment
            or parse_qs(url.query) != {"locale": [item["region_code"]]}):
        raise SnapshotError("Attribution link does not match title/namespace/region")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SnapshotError("Duplicate JSON keys make a snapshot ambiguous")
        result[key] = value
    return result


def decode_provider_response(response):
    """Validate the wire response before normal JSON parsing can collapse keys."""
    if response.status_code != 200:
        raise SnapshotError("Expected HTTP 200 for an availability snapshot")
    return response.json(object_pairs_hook=_unique_object)


def validate(item):
    """Return a complete offer set, or reject; absent regions are never empty.

    Nonempty region objects follow the endpoint's full regional offer-set
    semantics. Empty deletion requires all five categories explicitly empty;
    link-only objects and omitted countries do not prove absence.
    """
    path = identity(item)
    proof = item.get("provenance")
    if not isinstance(proof, dict):
        raise SnapshotError("Missing source provenance")
    signature = build_request_signature(path, None)
    if (proof.get("source") != "tmdb" or proof.get("request_path") != path
            or proof.get("request_parameters") != {} or proof.get("request_signature") != signature):
        raise SnapshotError("Incompatible source request provenance")
    if item.get("outcome") == "failed":
        status = proof.get("response_status")
        if status is not None and (type(status) is not int or not 400 <= status <= 599):
            raise SnapshotError("Invalid provider failure status")
        attempted = timestamp(item.get("attempted_at"))
        return {"outcome": "failed", "attempted": attempted, "signature": signature,
                "retryable": status is None or status in RETRYABLE_STATUS_CODES,
                "failure_class": "provider_transport" if status is None else f"http_{status}", "offers": []}
    if item.get("outcome") != "response" or proof.get("response_status") != 200:
        raise SnapshotError("Only verified successful responses can reconcile offers")
    collected = timestamp(proof.get("fetched_at"))
    raw = item.get("raw_response")
    if not isinstance(raw, str) or hashlib.sha256(raw.encode()).hexdigest() != proof.get("response_sha256"):
        raise SnapshotError("Response body checksum mismatch")
    try:
        response = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, TypeError):
        raise SnapshotError("Malformed source response") from None
    if (not isinstance(response, dict) or set(response) != {"id", "results"}
            or type(response["id"]) is not int or response["id"] != item["tmdb_id"]
            or not isinstance(response["results"], dict)):
        raise SnapshotError("Incomplete response or mismatched TMDb identity")
    region = response["results"].get(item["region_code"])
    if region is None:
        raise SnapshotError("missing_region: absence is not authoritative empty availability")
    if not isinstance(region, dict) or set(region) - {"link", *GROUPS}:
        raise SnapshotError("Malformed region or unsupported offer category")
    link = source_link(region.get("link"), item)
    offers, seen = [], set()
    for group, offer_type in GROUPS.items():
        providers = region.get(group, [])
        if not isinstance(providers, list):
            raise SnapshotError("Partial/malformed offer category")
        for provider in providers:
            if not isinstance(provider, dict):
                raise SnapshotError("Malformed provider")
            provider_id, name, priority = (provider.get(k) for k in ("provider_id", "provider_name", "display_priority"))
            if (type(provider_id) is not int or provider_id <= 0 or not isinstance(name, str)
                    or not 1 <= len(name.strip()) <= 100 or any(ord(c) < 32 for c in name)
                    or (priority is not None and (type(priority) is not int or priority < 0))):
                raise SnapshotError("Invalid provider identity/name/priority")
            key = (str(provider_id), offer_type)
            if key in seen:
                raise SnapshotError("Duplicate provider/category is ambiguous")
            seen.add(key)
            offers.append({"source_provider_id": str(provider_id), "provider_name": name.strip(),
                           "availability_type": offer_type, "display_priority": priority, "source_url": link})
    if not offers and not set(GROUPS) <= set(region):
        raise SnapshotError("Incomplete empty region: all five explicit empty categories required")
    return {"outcome": "success" if offers else "empty", "collected": collected,
            "signature": signature, "source_url": link,
            "offers": sorted(offers, key=lambda x: (int(x["source_provider_id"]), x["availability_type"]))}
