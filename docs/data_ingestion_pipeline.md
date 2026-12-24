# Data Ingestion Pipeline

## 1. Purpose and Rules

This is the canonical ingestion guide for InsightStream / CineLens.

Both existing databases have 016 and 017 (verified December 13, 2026). Availability refresh operations are owned by the
[regional reconciliation guide](availability_reconciliation.md), including exact
assessment, snapshot, review, approval and deployment commands. Testing is owned
by [the protected testing guide](backend_testing.md). The old combined availability/
certification importer remains additive and is not the availability refresh path.

InsightStream stores normalized local data for detail pages, discovery, ratings, availability, certification, series lifecycle, people, and future source signals. The local PostgreSQL database is the app source of truth at runtime.

External providers are used through backend/offline ingestion only:

- The frontend must not call TMDb, IMDb, Letterboxd, or other provider sources directly.
- Fetch/build scripts create raw files, processed previews, and run reports.
- Import scripts must be reviewed in dry-run mode first.
- Database writes require an explicit reviewed write operation: the script's
  `--apply`/`--write` flag or the availability `apply` subcommand and its extra guards.
- Do not scrape websites.
- Do not import or summarize review text without an approved source/legal plan.
- Local datasets such as IMDb and Letterboxd snapshots must not be committed unless explicitly intended.
- Raw provider payloads and temporary retry artifacts should stay out of normal commits.

Keep this pipeline map and its links current when ingestion changes. Maintain
detailed domain procedures in their owning guide rather than duplicating recipes.

## 2. Current Ingestion Status

| Area | Status | Main scripts | DB writes? | Notes |
| ---- | ------ | ------------ | ---------- | ----- |
| TMDb metadata/content/video fetch | Implemented | `analytics/scripts/ingestion/fetch_tmdb_sample.py` | No | Fetches/reuses TMDb raw details with appended videos, credits, external IDs, and writes `sample_mapping_preview.json`. |
| Metadata import | Implemented | `analytics/scripts/ingestion/import_content_metadata_from_preview.py` | Only with `--apply` | Imports content rows, external IDs, genres, posters/backdrops, lifecycle metadata, season summaries, latest activity dates, and safe series status refreshes. |
| TMDb video import | Implemented | `analytics/scripts/ingestion/import_content_videos_from_preview.py` | Only with `--apply` | Imports normalized video records, authoritative complete snapshots, deterministic primary selection, and per-title fetch state. |
| Poster/backdrop update behavior | Implemented | `analytics/scripts/ingestion/update_posters_from_tmdb_preview.py`, metadata importer | Only with `--apply` | Seed poster/backdrop values exist for base titles. Current scalable imports use metadata preview fields while preserving curated conflicts unless importer policy allows update. |
| Credits/people preview/import | Implemented | `analytics/scripts/ingestion/build_tmdb_credits_preview.py`, `analytics/scripts/ingestion/import_people_credits_from_preview.py` | Import only with `--apply` | Builds and imports top cast plus unified key crew into `people`, `person_external_ids`, and `content_people`. |
| Person details import | Implemented | `analytics/scripts/ingestion/fetch_tmdb_person_details.py`, `analytics/scripts/ingestion/import_person_details_from_preview.py` | Import only with `--apply` | Imports missing biography, profile, known-for department, birthday, and place-of-birth fields for local people matched by provider IDs. |
| Regional availability refresh | Deployed on 017 | `analytics/scripts/refresh/refresh_availability.py` | `apply` only, reviewed digest + exact target required | IN/US complete snapshot reconciliation, authoritative empty protection, collection state and explicit geography. See the domain guide. |
| Legacy combined availability/certification import | Additive compatibility path | `analytics/scripts/ingestion/fetch_tmdb_availability_certification.py`, `analytics/scripts/ingestion/import_availability_certification_from_preview.py` | Both domains can change with `--apply` | Not a refresh reconciler or certification-only importer. Requires a separate legacy operation review. |
| Series refresh planner/fetch/import | Implemented | `analytics/scripts/refresh/plan_series_refresh.py`, `analytics/scripts/ingestion/fetch_tmdb_sample.py`, `analytics/scripts/ingestion/import_content_metadata_from_preview.py` | Planner/fetch no; import only with `--apply` | Plans refresh targets for active/recent series and refreshes dynamic lifecycle/status fields. |
| TMDb ratings import | Implemented | `analytics/scripts/ingestion/import_content_ratings_from_preview.py` | Only with `--apply` | Previews detail receipts. Optional bounded collection and separately approved ratings-only writes are documented in section 9. |
| IMDb ratings import | Implemented | `analytics/scripts/ingestion/import_imdb_ratings.py` | Only with `--apply` | Requires acquisition time and canonical evidence. See section 9 for approval requirements. |
| Letterboxd ratings preview/import | Implemented | `analytics/scripts/ingestion/preview_letterboxd_ratings_match.py`, `analytics/scripts/ingestion/import_letterboxd_ratings_from_preview.py` | Import only with `--apply` | Historical previews are inspection-only. Require a licensed, dated, dual-ID site aggregate for any write. Letterboxd is displayed as a dataset snapshot and excluded from InsightStream Score v1. |
| TMDb keywords preview/import | Implemented | `analytics/scripts/ingestion/build_tmdb_keywords_preview.py`, `analytics/scripts/ingestion/merge_tmdb_keywords_retry_preview.py`, `analytics/scripts/ingestion/import_tmdb_keywords_from_preview.py` | Import only with `--apply` | Fetches movie/TV keyword preview/report, supports retry/merge, and imports raw provider keywords into normalized keyword tables. |
| Keyword-to-signal preview | Implemented, preview-only | `analytics/scripts/source_signals/build_keyword_signal_preview.py` | No | Reads imported TMDb keywords from DB, applies curated mapping config, and writes local source-signal preview/report JSON only. |
| Source signal storage import | Implemented | `analytics/scripts/source_signals/import_source_signals_from_preview.py` | Only with `--write` | Imports current source signals and productized watch guidance from the clean preview into storage tables. |
| Source signal decision layer API | Implemented | `backend/app/services/source_signal_service.py`, content detail API | No | Reads stored source signals/watch guidance and builds compact `decision_layer.display` copy through a deterministic evidence plan, semantic deduplication, governed copy roles, and controlled templates. |
| Homepage sections API | Implemented | `backend/app/services/content_service.py`, `GET /content/home` | No | Builds backend-powered homepage rails from local catalog data with bounded candidate pools and deterministic weekly/daily rotation. |
| Decision display QA audit | Implemented | `analytics/scripts/audits/audit_decision_display_quality.py` | No | Read-only catalog audit for unsupported evidence, generic identity, concept duplication, raw-label grammar, repetition, punctuation, spoiler risk, and catalog template overuse. |
| Source signal mapping QA audit | Implemented | `analytics/scripts/audits/audit_source_signal_mapping_quality.py` | No | Read-only audit for stored signal richness, missing dimensions, generic genre/subgenre coverage, fallback dependency, and unmapped keyword opportunities. |
| Ingestion health check | Implemented | `analytics/scripts/audits/check_ingestion_health.py` | No | Read-only health checks for target coverage, metadata completeness, ratings, availability, people, and series lifecycle data. |

Not implemented yet:

- Watch Profile UI from source signals.
- Review ingestion.
- Review-derived signals.
- LLM-assisted summaries from approved stored signals.

## 3. Environment and Prerequisites

Activate the backend virtual environment before running Python scripts if dependencies are installed there:

```bash
cd backend
source .venv/bin/activate
cd ..
```

Database-aware legacy scripts need `DATABASE_URL` from the configured private
environment. See [connection precedence](backend_database_setup.md#connection-precedence).
The availability CLI instead requires an explicit known `--database` name and
resolves its credentials through the existing local tooling. Do not paste real
connection URLs or secrets into terminal commands, logs or documentation.

TMDb fetch scripts need `TMDB_READ_ACCESS_TOKEN` supplied through the private
environment. Do not type an actual token into a tracked script or an inline shell
command that may enter history. Nonsecret fetch preferences can be exported:

```bash
export TMDB_LANGUAGE=en-US
export TMDB_VIDEO_LANGUAGES=en,null
```

Local rating dataset paths:

```text
analytics/datasets/imdb/snapshots/2026-12-14/title.ratings-3.tsv
analytics/datasets/imdb/title.ratings.tsv  (historical June comparison only)
analytics/datasets/letterboxd/
```

Dataset directories are ignored by git. Do not commit downloaded IMDb or Letterboxd dataset files.

Database schema/sample/index setup belongs in `docs/backend_database_setup.md`. After the base database setup, run ingestion scripts from the repository root.

## 4. Full Metadata Setup Flow

This is a reference for a **separately approved new database/catalog**, not a
rebuild procedure for the existing 200-title database. Provision and validate its
managed schema through [the database guide](backend_database_setup.md); the raw
15-title seed and declarative SQL alone do not reconstruct the current catalog or
all managed versions. Never replay them on an existing database.

After schema preparation, the following stages illustrate dependency order.
Network fetches and each data apply require their own approval/review; do not
execute this entire block as an unattended script:

```bash
# 1. Fetch/build TMDb content preview.
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample

# 2. Review metadata import.
python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview

# 3. Apply metadata import.
python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview --apply

# 4. Confirm metadata import idempotency.
python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview

# 5. Review, apply, and confirm video import idempotency.
python3 -m analytics.scripts.ingestion.import_content_videos_from_preview
python3 -m analytics.scripts.ingestion.import_content_videos_from_preview --apply
python3 -m analytics.scripts.ingestion.import_content_videos_from_preview

# 6. Build and import credits/people.
python3 -m analytics.scripts.ingestion.build_tmdb_credits_preview
python3 -m analytics.scripts.ingestion.import_people_credits_from_preview
python3 -m analytics.scripts.ingestion.import_people_credits_from_preview --apply
python3 -m analytics.scripts.ingestion.import_people_credits_from_preview

# 7. Fetch and import person details.
python3 -m analytics.scripts.ingestion.fetch_tmdb_person_details
python3 -m analytics.scripts.ingestion.import_person_details_from_preview
python3 -m analytics.scripts.ingestion.import_person_details_from_preview --apply
python3 -m analytics.scripts.ingestion.import_person_details_from_preview

# 8. Assess availability without HTTP or DB writes.
python3 -m analytics.scripts.refresh.refresh_availability assess --database insightstream_db --region IN --limit 3
# For a separately approved run, follow the availability guide's
# bounded fetch -> saved snapshot -> reviewed preview -> approved apply -> verify.
# Certification remains a separate legacy-domain review; do not substitute the
# additive combined importer for regional snapshot reconciliation.

# 9. Ratings are a separate review. See section 9 before any source import.
# Do not chain ratings applies into a metadata batch.

# 10. Health check.
python3 -m analytics.scripts.audits.check_ingestion_health --expect-imdb --expect-letterboxd --expect-tmdb-keywords
```

The first run of every import script should be reviewed before applying. The dry-run after apply should be clean or show only intentional unchanged rows.

## 5. TMDb Metadata and Content Pipeline

Fetch or rebuild the processed metadata preview:

```bash
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample
```

Useful selection examples:

```bash
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample --priority batch_test_5
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample --source-id 603
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample --targets analytics/config/series_refresh_targets.json --refresh
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample --priority batch_test_5 --limit 5
```

The fetch script writes:

```text
analytics/processed/tmdb/sample_mapping_preview.json
analytics/processed/tmdb/run_reports/content_fetch_run_report.json
analytics/processed/tmdb/run_reports/content_video_retry_targets.json
analytics/processed/tmdb/run_reports/content_video_review_targets.json
```

Movie and TV detail requests use one source call per title:

```text
GET /movie/{tmdb_id}?append_to_response=videos&language={TMDB_LANGUAGE}&include_video_language={TMDB_VIDEO_LANGUAGES}
GET /tv/{tmdb_id}?append_to_response=videos&language={TMDB_LANGUAGE}&include_video_language={TMDB_VIDEO_LANGUAGES}
```

Authentication uses `Authorization: Bearer ...`. Tokens and authorization headers are
never written to previews or reports. Request controls are CLI-configurable:

```bash
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample \
  --video-languages en,null \
  --batch-size 25 \
  --concurrency 3 \
  --request-timeout 15 \
  --max-retries 3
```

Timeouts, connection failures, HTTP 429, and HTTP 500/502/503/504 are retried with
bounded exponential backoff and jitter. `Retry-After` is respected for 429 responses.
HTTP 400/401/403/404 are not retried by default. Raw-file reuse plus per-target run
reports make interrupted runs resumable; legacy cached detail payloads without an
appended `videos` namespace are refetched when a token is available and otherwise
marked incomplete. Only automatic retry classes (transient network failures, rate
limits, and retryable provider server failures) are written to
`content_video_retry_targets.json` in the same target format accepted by the fetcher:

```bash
python3 -m analytics.scripts.ingestion.fetch_tmdb_sample \
  --targets analytics/processed/tmdb/run_reports/content_video_retry_targets.json \
  --refresh
```

An empty retry-target file is written after a clean run so an older failure list
cannot be mistaken for current work. Permanent provider failures, incompatible cache
without credentials, and normalization issues are written to
`content_video_review_targets.json`; that artifact is for operator review and is not
scheduled for repeated automatic retries.

The bulk fetcher's legacy cache behavior below is retained. The shared refresh
executor uses the stricter one-hour/verified-provenance policy documented in
[Shared content refresh orchestration](#shared-content-refresh-orchestration).

Every fetched raw response has a `.meta.json` sidecar containing the source-fetch
time, request path, normalized response-affecting parameters, and a secret-free
SHA-256 request signature. Cache reuse requires a matching signature. Reusing a
matching cache preserves the original source-fetch time; preview generation does not
make old source data look freshly fetched. Legacy parameterless cache files use file
mtime with an explicit `legacy_file_mtime` origin. Parameterized legacy or incompatible
detail caches must be refetched, or fail clearly when no bearer token is available.
Sidecar `fetched_at` must be timezone-aware ISO 8601. A malformed value triggers a
refetch when credentials are available; without credentials, cache reuse falls back
conservatively to file mtime and labels the origin `legacy_file_mtime`.

`TMDB_VIDEO_LANGUAGES` and `--video-languages` accept a maximum of eight deduplicated
ISO 639-1 values plus the literal `null`. A target's original language is added when it
is already known before the detail request. The pipeline never makes a second videos
request to discover language metadata. The deterministic request order is configured
detail-language base code, known original language, configured extras, then configured
`null` fallback; lower-priority extras are dropped if the merge would exceed eight.
The detail-language base code is persisted as `videos_preferred_language` and is used
unchanged by preview and importer primary selection. Original language broadens the
source request but never silently replaces the ranking preference.

Import pattern:

```bash
python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview
python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview --apply
python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview
```

Important importer behavior:

- It matches content through provider external IDs where available.
- It preserves curated non-empty conflicts unless a field is intentionally safe to refresh.
- Dynamic series lifecycle fields can be refreshed safely.
- Existing series `content.status` can update from valid TMDb refresh previews.
- It does not blindly overwrite poster/backdrop conflicts.
- It updates `latest_activity_date` for series from valid aired dates, not future next episode/season dates.
- It stores provider-backed original title and original language when available:
  - movies use TMDb `original_title`
  - series use TMDb `original_name`
  - both use TMDb `original_language`
- The detail API/page uses original language for the language pill when present, falls back to legacy `language`, and does not infer dubbed-language availability.
- It prints affected content and series metadata titles when rows would be inserted/updated in dry-run mode, and when rows are inserted/updated with `--apply`.

### 5.1 TMDb Video Metadata

The metadata preview includes source video counts, normalized accepted records,
ignored provider records, warnings, rejection reasons, snapshot completeness,
stale-cleanup authority, retry disposition, source-fetch time, cache origin/signature,
requested/preferred languages, and the selected primary key. Accepted
fields are TMDb `key`, `site`, `type`, `name`, `official`, `iso_639_1`,
`iso_3166_1`, `published_at`, and `size`. Empty keys and structurally unsafe identities
are rejected. A malformed optional `published_at` becomes null with a warning and does
not make the snapshot incomplete. Unsupported providers with a stable site/key identity
are classified as intentionally ignored/non-playable rather than malformed; they do
not by themselves disable stale cleanup.

Storage uses:

- `content_videos` for normalized provider rows, unique by content/source/site/key;
- `content_primary_videos` for one primary selection per content item;
- `content_video_fetch_state` for success, valid-empty, failed, and incomplete state.

Run the importer from the repository root:

```bash
python3 -m analytics.scripts.ingestion.import_content_videos_from_preview
python3 -m analytics.scripts.ingestion.import_content_videos_from_preview --apply
python3 -m analytics.scripts.ingestion.import_content_videos_from_preview
```

A valid empty source snapshot and a fully normalized non-empty snapshot are
authoritative: stale TMDb rows are removed. A non-empty all-rejected snapshot is
incomplete. A mixed accepted/rejected snapshot may upsert accepted records but cannot
delete unmatched rows. Harmless duplicate source identities do not make an otherwise
complete snapshot unsafe. Failed, malformed, incomplete, count-inconsistent, or
unfingerprinted snapshots never remove existing videos. During an unsafe update the
current primary is retained while it still exists; if none exists, selection uses the
safe union of existing and accepted rows. Rows from another source are preserved.
Each title is applied in its own transaction and output names the affected
title/content/TMDb IDs. Repeated apply runs do not create duplicate rows or rewrite
unchanged video metadata.

Primary selection is deterministic and trust-first: official YouTube trailer,
official YouTube teaser, unofficial YouTube trailer, then unofficial YouTube teaser.
Within a class, preferred/neutral/other language is followed by a small preference for
the standard trailer over explicitly audio-described or sign-language variants, then
official/main/final naming, recent publication, and stable provider identity. These
accessibility variants remain accepted, stored, and available as related videos; they
remain eligible as primary when no stronger standard candidate exists, and official/type
quality still outranks this penalty. Clips, featurettes, unsupported sites, and arbitrary
row order cannot become primary.

Language is ranking metadata, not a validation requirement. Valid returned trailers
and teasers in Hindi, Korean, Japanese, Tamil, Telugu, or any other language are stored
and remain eligible. Trust/type class precedes language, so an official non-English
trailer outranks an unofficial English trailer. When candidates are otherwise equal,
the configured display/detail language wins; neutral and other returned languages are
deterministic fallbacks. Every accepted language variant remains available in `videos`.

The primary pointer is protected by a composite database foreign key, so a video from
one content item cannot be selected for another. The source-identity unique index also
serves current per-content and per-content/source lookups; redundant prefix and
status-only indexes are intentionally omitted.

Storage retains the complete accepted source snapshot, including trailers, teasers,
clips, featurettes, behind-the-scenes media, bloopers, and opening credits. The current
details API deliberately exposes only Trailer and Teaser rows through `videos`, plus
the optional `primary_video`, in one PostgreSQL-backed response. Other stored types are
reserved for possible future extras functionality and are not deleted or hidden from
the ingestion snapshot.

Within the public trailer/teaser list, primary is first, followed by official trailers,
official teasers, unofficial trailers, and unofficial teasers, then publication date
and stable source/row tie-breakers. Every returned item includes source identity,
normalized metadata, `is_primary`, `is_playable`, and safe derived URLs. A future
frontend can derive related trailers/teasers with
`videos.filter(video => !video.is_primary)` without another request. YouTube watch
URLs use `youtube.com/watch`, embeds use `youtube-nocookie.com/embed`, and both are
derived only from validated keys. No raw HTML or source payload is returned.

Fetch state stores processing-attempt time separately from the last successful source
fetch. Failed/incomplete attempts update status/error and `last_attempted_at` while
preserving the prior `last_fetched_at`. The valid-empty flag is database-constrained to
the `empty` status.

Recommended future refresh cadence (not scheduled in Phase 1): upcoming titles daily;
new releases/currently airing titles every 1-3 days; announced future seasons weekly;
older or ended titles monthly or on demand.

The title-detail frontend consumes `primary_video` for its compact hero Trailer/Teaser
action and builds the primary-first `Trailers & More` rail from the same response's
`videos` array, so it makes no second video request. A single safe video omits the
redundant rail while keeping the hero action. Playable items are revalidated against the
exact YouTube no-cookie embed host and validated source key in the browser. The single
modal iframe is mounted only after a deliberate click and unmounted on close; thumbnail
URLs use only `i.ytimg.com`. Non-playable records are omitted from the interface, while
non-English, subtitled, and accessibility-specific trailer variants remain eligible
and visible when safely playable. Other accepted source video types remain backend-only
for possible future extras support.
- Use the row-level sections such as `Would update content rows`, `Updated content rows`, and `Updated series metadata rows` to verify which titles and fields changed before and after a metadata refresh.

Processed previews are latest-run files. They are not always full-catalog snapshots. If a preview was generated with `--priority`, `--source-id`, or a target file, downstream preview builders may process only that subset.

Existing local databases created before original-title/language support should run:

```bash
psql "$DATABASE_URL" -f backend/migrations/011_add_content_original_title_language.sql
```

Existing local databases created before person birthday/place-of-birth support should run:

```bash
psql "$DATABASE_URL" -f backend/migrations/012_add_person_birthday_birthplace.sql
```

## 6. Credits and People Pipeline

Build credits preview:

```bash
python3 -m analytics.scripts.ingestion.build_tmdb_credits_preview
```

Import people and credits:

```bash
python3 -m analytics.scripts.ingestion.import_people_credits_from_preview
python3 -m analytics.scripts.ingestion.import_people_credits_from_preview --apply
python3 -m analytics.scripts.ingestion.import_people_credits_from_preview
```

Fetch person details:

```bash
python3 -m analytics.scripts.ingestion.fetch_tmdb_person_details
```

Useful person detail options:

```bash
python3 -m analytics.scripts.ingestion.fetch_tmdb_person_details --missing-only --limit 20
python3 -m analytics.scripts.ingestion.fetch_tmdb_person_details --all --limit 10
python3 -m analytics.scripts.ingestion.fetch_tmdb_person_details --source-person-id 525 --refresh
python3 -m analytics.scripts.ingestion.fetch_tmdb_person_details --name "Christopher Nolan" --refresh
```

Import person details:

```bash
python3 -m analytics.scripts.ingestion.import_person_details_from_preview
python3 -m analytics.scripts.ingestion.import_person_details_from_preview --apply
python3 -m analytics.scripts.ingestion.import_person_details_from_preview
```

Person details use TMDb person fields `birthday` and `place_of_birth` when present.
Both are imported only into empty local fields; existing non-empty values are
preserved with conflict warnings. The detail API/page displays birthday and
birthplace as optional profile facts, and InsightStream does not infer
nationality from place of birth.

Safety rules:

- People are matched by `person_external_ids(source_name, external_id)`, not name alone.
- The pipeline avoids duplicate people and duplicate content-person relationships.
- Cast uses display order where available.
- Unified crew includes key crew roles such as directors, creators, writers, producers, and executive producers where provider data supports them.
- TV aggregate credits are preferred for series cast when available; regular TV credits are a fallback.
- Person detail import fills missing safe fields such as biography, profile URL, and known-for department.
- The frontend uses local backend APIs only for cast, crew, and person pages.
- Episode-level credits are out of scope.

## 7. Availability and Certification Pipeline

### Current regional availability workflow

Migration 017 is deployed. Collection and application each require an approved
operation. Begin with this read-only command from the repository root:

```bash
python3 -m analytics.scripts.refresh.refresh_availability assess --database insightstream_db --region IN --limit 3
```

Use the [availability operator guide](availability_reconciliation.md#operator-commands)
for the exact later `fetch`, `preview` and `apply` commands and explicit schema/data
approval gates. Only `fetch --network` permits HTTP. Fetch creates local files;
preview is read-only in PostgreSQL but writes a local review; apply consumes saved
artifacts, never refetches and requires an approved digest plus exact database name.

The complete snapshot is scoped to canonical content/TMDb movie-or-TV identity,
source and region. All five offer categories remain distinct. Successful empty,
missing region, incomplete response, provider failure and stale replay have
different outcomes; only authoritative complete results can remove offers.

Country is preserved in discovery/detail/platform navigation. Details with an
explicit country do not silently show another country. Default fallback geography,
unverified legacy listings and source verification times are identified. See the
domain guide for the retained legacy list-fallback limitation and attribution.

### Legacy combined availability/certification path

`fetch_tmdb_availability_certification.py` and
`import_availability_certification_from_preview.py` still exist for the historical
combined flow. The importer adds/skips offers and may update certifications and
compact age ratings; it does not reconcile availability, verify regional freshness
or offer a certification-only flag. Old-format previews cannot authorize destructive
refresh. Old bulk `--all`, `--refresh` and additive `--apply` recipes have been
removed from this current refresh workflow. Any remaining legacy/certification
operation needs a separate scope and review of its actual combined effects.

## 8. Series Refresh Workflow

### Batch planning and review

Run from the repository root in the project environment. The default command
checks development in a read-only repeatable-read transaction, rolls back,
and creates a new private plan. The five holds below protect the 2F.2C pilot
if any of those titles becomes due. Holds never force a title into the plan.

```bash
umask 077
work=$(mktemp -d "$HOME/Library/Application Support/InsightStream/batch-XXXXXXXX")
root="$work/plan"
module=analytics.scripts.refresh.refresh_batch_review
python3 -B -m "$module" --root "$root" --hold-id 84 --hold-id 167 --hold-id 193 --hold-id 203 --hold-id 3962
```

Inspect `plan.json` before authorizing anything. Check identities, decisions,
language changes, blocked work, groups and logical request counts. Groups
default to five titles (use `--group-size` from 1 to 5 at planning time).
The wave names are `combined` for series plus videos and `videos` for video
only. Historical sidecars provide signed request parameters for language
comparison. They never supply a new success date.

Only after separate collection approval, set `pin` to the printed canonical
plan digest, `wave` to the approved wave and `budget` to its exact positive
logical count. Supply `TMDB_READ_ACCESS_TOKEN` privately in the environment.
Only the first command below makes network requests. Both revalidate the
plan against the database and local implementation.

```bash
python3 -B -m "$module" collect --root "$root" --wave "${wave:?}" --plan-sha256 "${pin:?}" --budget "${budget:?}" --live
python3 -B -m "$module" review --root "$root" --wave "${wave:?}" --plan-sha256 "${pin:?}" --output "$work/review-$wave-01"
```

Planning, collection and preview require **zero backups**. One details
request per title includes videos in English, the original language and
null. Three transport retries at most are allowed within a logical request.
Redirects are disabled. Keep the entire original private root intact.

#### Interrupted or rejected collection

The CLI holds an exclusive lock on `plan.json` and writes a reservation
before transport. The two synchronized logs, `$root/$wave.started` and
`$root/$wave/requests.log`, bind the plan digest, wave and ordered targets.
Each completed slot links to the seal of its exact evidence. HTTP 200 bodies
are retained even when rejected. Other HTTP errors retain status and body
hash only. Transport failures have no response body. Never log credentials.

The first failure or rejected response stops collection (exit 2). Inspect
the private evidence and run an offline review, even on an incomplete wave.
If the authorization remains valid, explicitly resume only that original
wave with the **same** total budget. This command may contact TMDb.

```bash
python3 -B -m "$module" collect --root "$root" --wave "${wave:?}" --plan-sha256 "${pin:?}" --budget "${budget:?}" --live --resume
```

Resume verifies every prior slot before sending anything. A complete success
is reused. A validated provider failure, exhausted retry chain or rejected
response stays spent. For example, a wrong identity or missing videos blocks
its entire group. Only untouched titles can be requested. Exit 1 indicates
prior failed slots on completed resume or blocked groups on review. Exit 0
does not authorize application. A new failure stops the resumed run again.

If the lock is busy, wait for its owner. If any slot is uncertain, a journal
copy is missing or damaged, or the plan or eligibility has changed, stop and
investigate. Never recreate missing records, remove a claim or retry from a
copied plan. A crash before the terminal seal reaches both logs consumes the
slot even if no request reached TMDb. The logs detect accidental loss, not
coordinated rewriting or loss of all independent records. No global ledger
exists across roots. Loss of the root or a rollback to an earlier copy needs
independent accounting and fresh authorization before any further requests.

Review can run on partial evidence. Use a new output directory each time.
Read `summary.md` alongside `index.json` and each group's detailed JSON.
Incomplete or blocked groups have no approval in the index. Check primary
changes, removals, empty snapshots, clearings, regressions, languages and
calendar differences. Reviewable does not mean approved. Bind any subsequent
decision to the exact plan, wave, index digest and ordered group IDs with
their manifest and replay review digests. Never authorize a subset of a group.

#### Atomic combined wave

Use the same intact root, the separately approved plan digest and the
combined review directory from above. The plan digest alone never authorizes
application. Review each change, including state-only refreshes, against
the sealed inputs. `planner_selected` records planner selection.
`application_eligible` is false throughout a blocked wave, including waiting
targets. A reviewable group cannot authorize a write. Only a complete
combined wave with `ready_for_approval` true can be considered.

The independent approval value is the canonical digest of the complete
`index.json` printed by review. It covers the database, plan and implementation,
ordered groups, membership, manifests, per-group reviews, prior state and
proposed effects. Cross-check the rendered summary. Never substitute a
file checksum, synthetic digest, previous approval or group digest.
The five pilot holds are required on development. The limit is 32 series
and 64 pending domains. No titles can be dropped to fit the limit.
Video-only groups are excluded. Standalone replay still accepts at most
five titles and retains its own backup gate.

**Future operator procedure, only after independent review and explicit
authorization.** Run from the repository root with the project environment
active. Planning, collection and review require no backups. Use a quiet
window with other writers stopped. Supply the original private paths and
independently approved digests. Do not regenerate captures or use an
extracted review ZIP as a journal.

```bash
umask 077
root="${ORIGINAL_PLAN_ROOT:?}"
review="${COMBINED_REVIEW_DIRECTORY:?}"
wave_cmd=(python3 -B -m analytics.scripts.refresh.apply_refresh_wave
  --database insightstream_db --root "$root" --review "$review"
  --plan-sha256 "${APPROVED_PLAN_SHA256:?}" --approval-sha256 "${APPROVED_WAVE_SHA256:?}")
```

After separate write approval, take **one** fresh backup for the transaction.
Wait for successful restore verification. Record its manifest path privately.

```bash
python3 backend/scripts/local_database.py backup
```

Set `BACKUP_MANIFEST` to the absolute manifest path returned above. Only the
following invocation applies the wave. Keep stderr and stdout in a new
private directory outside Git, even if the process loses its connection.
Do not run this command in a loop.

```bash
run=$(mktemp -d "${work:?}/apply.XXXXXXXX") &&
  "${wave_cmd[@]}" --apply --confirm-database insightstream_db --backup-manifest "${BACKUP_MANIFEST:?}" \
    > "$run/result.json" 2> "$run/boundary.txt"
```

Inspect the exit status and both files. Reserve a writer-free window from
backup start through separate verification. Allow time for backup and restore
verification plus at least a minute for the transaction and additional time
for readback and investigation. Three protected 32-title runs per workload
held the complete locks for at most 0.432 seconds, with simulated archives.
Real archive hashing, contention and data volume can extend this time.

The transaction uses the migration advisory lock and locks public tables
in name order, then the history table, against competing writes. Ordinary
reads remain possible. Lock acquisition has a three-second lock timeout,
statements have a 20-second timeout and the transaction has a 60-second
timeout. On the same connection it verifies the managed schema and backup
(restore evidence, age within 24 hours, target, archive, data, schema,
sequences and ledger), then revalidates eligibility and every group before
the first write. The same validated captures drive pre-commit verification.
Any failed check before commit rolls back all groups. Group size does not
set transaction size. Never reuse a stale backup across transactions.

Under these locks, the backup comparison hashes every row. Its ordered scan
also hashes the rows outside approved changes in the six refresh tables.
Core, metadata and primary rows are excluded only for reviewed changes.
Series state uses content ID, video state also requires TMDb, and changed
TMDb videos require the exact site and video key. All other providers stay
protected. Before writing, stderr records a preservation digest bound to
the approval, database, those protected rows, all 24 other tables, schema,
ledger and all sequences except `content_videos_id_seq`. After exact
target readback across all groups the transaction recomputes this digest
once. A mismatch aborts the entire transaction. This checks final values,
not intermediate updates that were undone within the transaction.

**Post-commit or uncertain outcome** — stop writes. Run this separate
read-only check using the original evidence and approval, without apply
flags or a backup. It rolls back its repeatable-read inspection.

```bash
check=$(mktemp "${run:?}/verification.XXXXXXXX") &&
  "${wave_cmd[@]}" > "$check" &&
  python3 -B - "$run/boundary.txt" "$check" <<'PY'
import json, re, sys
from pathlib import Path

before = re.findall(r"^Pre-write preservation SHA-256 ([a-f0-9]{64})$",
                    Path(sys.argv[1]).read_text(), re.MULTILINE)
post = json.loads(Path(sys.argv[2]).read_text())
if post["status"] != "verified" or post["pending"] != 0 or before != [post["preservation_sha256"]]:
    raise SystemExit("Stop. Preservation or convergence unconfirmed.")
print(post)
PY
```

Require `verified`, the expected title count and zero pending domains.
Verification uses the persisted transaction instant in Asia/Kolkata and
checks approved fields, preserved values, primary selections and bookkeeping.
It does not require refreshed titles still to be due. The read-only command
alone reports the **current** preservation digest. The comparison above
requires exactly one pre-write digest from that attempt. Compare the
application time and hash to `result.json` too if a commit result exists.
A later unrelated write can change the digest. Missing pre-write evidence
leaves preservation unproven by the approval alone. Retain the original
verified backup and verification database for investigation. If any check fails,
keep the evidence and inspect stored rows and fingerprints read-only.
Failure alone cannot prove rollback. Do not retry or restore automatically.
PostgreSQL sequence increments can survive rollback. Do not reset sequences.
Reconcile any gaps and obtain fresh matching backup evidence and renewed
approval before another transaction. Pause if scope or lock duration exceeds
the reviewed bounds. Never fall back to five-title commits.

### Isolated offline replay

Use this when a reviewed capture lives outside the shared caches. The ordinary
`run_content_refresh` command still filters a loaded or database-built plan.
Its executor resolves details under the standard raw directory and writes
inspection files under the processed tree. Its metadata importer owns a transaction
per preview, the video importer opens one per item, and attempts can be recorded
separately. Even ordinary `--offline` is a different workflow.

The dedicated command accepts one to five existing IDs. Repeat `--target` once
per ID. The only domain strings are `videos`, `series_metadata`, and
`series_metadata,videos` in that order. Movies support only videos. The set
must equal the pinned plan. Supply the manifest hash independently of the files.
From the repository root with the existing virtual environment active, set
`SOURCE` to a private absolute capture directory and `PIN` to the reviewed
SHA-256 of its SHA256SUMS. Replace the example targets with the **entire** plan.

```bash
umask 077
OUT=$(mktemp -d "$HOME/Library/Application Support/InsightStream/replay-XXXXXXXX")
replay=(python3 -B -m analytics.scripts.refresh.replay_content_refresh
  --database insightstream_db --source "${SOURCE:?}" --manifest SHA256SUMS
  --manifest-sha256 "${PIN:?}" --target 203:series_metadata,videos --target 167:videos)
"${replay[@]}" --output "$OUT/review.json"
"${replay[@]}" --output "$OUT/repeat.json"
cmp "$OUT/review.json" "$OUT/repeat.json"
```

Preview uses read-only repeatable read and rolls back. It never collects,
needs no provider token and creates a new file exclusively. Compare the
`review` objects if the execution day changed. Independently check the printed
SHA-256 over `review` with `scripts.database_snapshot.digest`. The digest binds
the database, pinned inputs, relevant module hashes, ID/domain lists, original
attempt and collection times, prior rows, primary selections, language coverage,
content and bookkeeping plans. Paths, runtime timestamps and the report's
execution day are excluded. Regenerate on any code or input change. Inspect
clearings, regressions, deletions, first selections and changes in coverage.
Historical and current decisions use Asia/Kolkata. Calendar drift blocks apply.
Aged captures are permitted with verified order. Never substitute import time.
A title or release-date disagreement, unmanaged primary, unsupported provider,
ambiguous identity or incomplete snapshot requires investigation.
If managed videos or a primary already exist, replay requires a verified
`content_video_fetch_state.last_fetched_at`. Missing state or a failure-only
row without that time blocks the entire batch, even for a matching capture.
Investigate the original successful receipt before retrying. Never substitute
file, row or replay time. First imports and newer captures after a verified
empty collection remain supported.

#### Future capture layout

From a trusted collector call
`analytics.scripts.refresh.isolated_evidence.package_captures(destination, captures)`.
Use an unused absolute Path under an existing private directory, with umask 077.
Each tuple contains the plan item, previous video languages, request log bytes,
original HTTP JSON bytes, formatted cache bytes and receipt sidecar bytes.
Keep the returned manifest checksum independently. A failed directory is evidence
only. Start again in a new one. Never execute helpers in an evidence directory.

- The item needs integer content_id, string tmdb_id, title, content_type,
  original_language and refresh_scopes. The helper emits plan.json with targets,
  path, params, prior_languages and item, plus SHA256SUMS. It writes
  `ID/request.json`, `ID/http-body.json`, `ID/{tv|movie}_TMDB_details.json`
  and the adjacent `.meta.json`. A pinned target can instead map its `files`
  keys request, body, cache and receipt to distinct relative paths.
- The successful request log records content_id, path, params, outcome
  `fetched`, receipt and attempts. The last attempt needs aware time and end,
  status 200, signature and original_sha256. The matching TMDb receipt contains
  source, fetched_at, request_path, request_parameters, request_signature,
  response_status and response_sha256 over the formatted bytes. Retain both
  originals. Use the production en-US details request with appended videos
  and English, original language and null. Never include headers or credentials.
- Manifest hashes protect consumed files. Reports elsewhere in an archive are
  never change instructions. Verify any enclosing archive separately. This
  adapter requires existing lifecycle rows for series metadata. It does not
  infer missing domains or accept partial cleanup.

#### Later application only after explicit independent approval

During a quiet window create and restore-verify a fresh backup using the
[database guide](backend_database_setup.md). Use its private manifest path.
Set `APPROVED` from an independent decision on this exact review, never from
the evidence manifest or by automatically reading the preview. Reuse the
same shell array and private review directory.

```bash
python3 backend/scripts/local_database.py backup
# Stop for verification and approval before the following command.
"${replay[@]}" --apply --confirm-database insightstream_db \
  --approval-sha256 "${APPROVED:?}" --backup-manifest "${BACKUP_MANIFEST:?}" \
  --review "$OUT/review.json"
# Run separately after confirmed commit. Expect review.pending_domains == 0.
"${replay[@]}" --output "$OUT/convergence.json"
```

Apply uses a single read-committed PostgreSQL transaction. Share row exclusive
locks briefly block writers to the seven relevant tables, including inserts.
The backup must be restore-verified within 24 hours and match the database.
The command revalidates the schema, evidence, current rows and digest under
lock. Only connection-level importer functions write. Before commit, replay
requires zero pending domains and verifies the recorded attempt, source times,
status, failure reset and domain-specific provenance for each write. Server
transaction time supplies application times. State-only series keep their
previous change timestamps, including nulls. A failed check or an
exception before commit rolls back the batch. Sequence allocation can leave
gaps. Never automatically retry or restore after uncertain commit status.
Inspect with a fresh read-only preview. After a confirmed commit, reversal
requires a separately reviewed recovery decision.

### Shared content refresh orchestration

**Current prerequisite:** migration 016 is applied to both existing databases,
verified November 9. Do not re-register their baselines or replay 016. Availability
requires 017 and is not included in this series/video scope.

The DB-backed shared planner adds video refresh readiness without replacing the
established series rules. It paginates canonical local content/TMDb identities,
keeps series and video reasons/timestamps separate, and writes ignored artifacts to
`analytics/processed/tmdb/`.

```bash
# Plan all due series/video work. No provider requests or database writes.
python3 -m analytics.scripts.refresh.run_content_refresh --plan-only --scope all

# Bounded comparison: may call TMDb and write ignored caches/previews; no DB writes.
python3 -m analytics.scripts.refresh.run_content_refresh --dry-run --scope all --limit 3

# After review and approval: apply ONE exact reviewed title using its saved cache,
# with no HTTP. Set this to that reviewed title's numeric internal ID.
REVIEWED_CONTENT_ID="<reviewed-internal-id>"
python3 -m analytics.scripts.refresh.run_content_refresh --apply --scope all --content-id "$REVIEWED_CONTENT_ID" --offline

# Explicit force-network comparison (API calls, caches, no database writes).
python3 -m analytics.scripts.refresh.run_content_refresh --dry-run --scope all --limit 3 --refresh

# Explicit replay: no HTTP, verified compatible cache required; source age retained.
python3 -m analytics.scripts.refresh.run_content_refresh --dry-run --scope all --limit 3 --offline

# A canonical local TMDb target is forced even when not due.
python3 -m analytics.scripts.refresh.run_content_refresh --dry-run --scope all --source-id 94997

# Equivalent focused video entry point.
python3 -m analytics.scripts.refresh.refresh_content_videos --dry-run --source-id 94997
```

`--plan-only` only queries PostgreSQL and writes the ignored plan. `--dry-run` may
fetch/reuse raw TMDb details and write ignored previews/reports, but runs both existing
importers without writes. `--apply` is the only mode that writes PostgreSQL. The modes
are mutually exclusive.

Video cadence defaults are lifecycle-aware: upcoming titles daily, recent releases
and currently airing series every two days, announced future seasons weekly, and
older movies/ended series every 30 days. Valid empty snapshots use the same cadence.
Transient failures back off for one day and then two days. On the third consecutive
failure, the target and current run report move to manual review. Permanent failures
and incomplete normalization are never automatically retried; an explicit target can
still force a reviewed retry. Successful and valid-empty snapshots reset the failure
counter.
Series selection uses the same seven-day/event rules below, with verified
`content_series_fetch_state.last_successful_at` as the input timestamp. Legacy
`content_series_metadata.last_refreshed_at` is an import/value-change timestamp,
not proof of collection. Existing rows receive no fabricated freshness/backfill.
Unknown active-series collection age is due; ended/cancelled exclusions remain.
Series transient failures use the existing one-/two-day retry limit; permanent or
normalization failures require explicit review. A persisted `started` attempt
identifies an interruption and can be retried.

Refresh cache policy is deliberately separate from legacy bulk ingestion: normal
online execution reuses a response only when its sidecar proves TMDb HTTP 200,
the exact request path, normalized parameters/signature and a timezone-aware
collection time with **0 <= age < 3,600 seconds**. Future times, missing/invalid
sidecars, corrupt JSON, mismatched language/signature or a mismatched recorded body
checksum trigger refetch online and rejection offline. New sidecars bind the raw
bytes with SHA-256; older otherwise valid sidecars without that optional checksum
are accepted. Sidecars are local provenance records, not provider-signed evidence.
Filesystem modification time never establishes refresh freshness. `--refresh`
always requests HTTP; `--offline` never requests HTTP and permits older verified
responses. They are mutually exclusive. Without credentials, normal mode can
reuse only a recent verified cache; it does not silently become offline replay.
Cache reuse is reported as `reused`, with its original `source_fetched_at`.
`collection_success` is true only for a new HTTP collection;
`verified_response_available` also covers a verified cached response. Domain
success and committed-write flags remain separate from both.

Local execution preconditions are **blocked**, not provider failures: missing
credentials, absent/invalid offline cache, expired cache without a token, or
incompatible cached identity/signature leave both domain states completely
unchanged. These runs exit nonzero and appear in `blocked_targets` and the
`blocked` domain totals, rather than provider retry/manual-review lists. Correct
the local inputs and rerun; normal planner eligibility is preserved. No new
successful collection is invented. A series `started` row is committed only after
local preconditions pass and immediately before an actual HTTP request. Cached
responses record their attempt/application bookkeeping atomically when accepted.

| Series state field | Meaning |
|---|---|
| `last_attempted_at` | Start of an accepted execution attempt: recorded before actual HTTP, or atomically with accepted cache application; local blocks/older replay leave it untouched |
| `last_source_fetched_at`, `last_source_origin`, `last_request_signature` | Latest verified response considered, even if domain application fails; a reused response retains its source time |
| `last_successful_at` | Verified source time successfully applied to the series domain; advances even when values are unchanged |
| `last_applied_at` | Transaction/application time; never used as source freshness |
| `last_changed_at`, `change_source_at` | Time persisted lifecycle values actually changed, and the responsible response's source time |
| `last_status`, retry/error/count fields | Domain application/attempt outcome, independently of successful HTTP collection |

Success and lifecycle updates commit together. Failed HTTP/application preserves
prior values and successful collection age. An older response cannot overwrite
newer successfully applied series data. Older compatible series/video snapshots
are explicit `skipped` / `older_snapshot` no-ops: no metadata, video, timestamp,
failure counter or retry disposition changes. They do not mark a new collection
or turn a healthy title into a manual-review case. Reapplying an identical snapshot changes
no lifecycle values or change timestamp (attempt/application bookkeeping advances).
The legacy `last_refreshed_at` stays unchanged for unchanged imports and is no
longer the planner's freshness input. Video success/valid-empty retains its existing
source-time contract in `content_video_fetch_state.last_fetched_at`. Older video
snapshots also cannot regress a newer success and leave the complete existing
fetch state intact.

Genuine apply-mode provider request failures are persisted in `content_video_fetch_state`: they
advance `last_attempted_at`, preserve the previous successful `last_fetched_at`, and
record a sanitized error, retryability, failure class, and consecutive failure
count. Series failures are recorded independently in the new state table. Dry
runs perform validation/comparison without persisting attempts, successes or
failures; report fields explicitly identify database writes. Operational runs exit non-zero when any requested
domain is failed or incomplete; a valid empty video snapshot is successful and does
not fail the run.

Video-only work issues one movie/TV details request with appended videos and never
requests credits, aggregate credits, external IDs, keywords, or availability. A
series selected for both domains also uses one details-plus-videos response, then
passes that response independently through the existing series normalizer/importer
and video normalizer/importer. One domain may therefore succeed while the other is
reported incomplete or failed. Series-metadata-only work keeps the legacy appended
details request/cache shape but does not normalize, import, or update video state.
No scheduler is installed. Saved plans carry selections, not collection evidence:
execution rechecks canonical IDs and cache age/signature; duplicate titles fail
validation. Source collection success and each domain's application outcome are
reported separately. Review both domains after interruption; a completed domain
does not need a second provider request when the verified cache is still recent.

Before any all-catalog run: approve/apply 016; take and restore-verify a fresh backup;
validate migration status/canonical identities; inspect a current plan; confirm
provider permissions, token, language and request budget; perform a small dry run
and reviewed bounded apply; inspect source times, domain failures, retry counts,
valid-empty outcomes and audit/planner parity. Preserve before/after fingerprints.
No all-200 refresh was performed in this milestone.

Generated files:

- `analytics/processed/tmdb/content_refresh_plan.json`
- `analytics/processed/tmdb/content_refresh_previews/`
- `analytics/processed/tmdb/run_reports/content_refresh_run_report.json`

The legacy bulk fetch/import commands remain available for their original import
purpose, but do **not** populate the new verified series collection state. Use the
shared executor above for freshness-aware refreshes. The legacy planner now also
requires 016 and reads verified collection state:

Use the series refresh planner for existing series already in the catalog:

```bash
python3 -m analytics.scripts.refresh.plan_series_refresh

python3 -m analytics.scripts.ingestion.fetch_tmdb_sample \
  --targets analytics/config/series_refresh_targets.json \
  --refresh

python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview

python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview --apply

python3 -m analytics.scripts.ingestion.import_content_metadata_from_preview

python3 -m analytics.scripts.audits.check_ingestion_health --expect-imdb --expect-letterboxd --expect-tmdb-keywords
```

Planner behavior:

- Selects series missing lifecycle metadata.
- Selects active series with no verified successful source collection.
- Selects active statuses such as `ongoing`, `upcoming`, and `unknown` when stale by the refresh window.
- Selects active series when `next_episode_air_date` is within the next 14 days.
- Selects active series when a stored `next_episode_air_date` has passed and the row was last refreshed before that date.
- Selects recently aired/recently active series when stale.
- Skips ended/cancelled series by default unless `--include-ended` or `--all` is used.

Useful planner options:

```bash
python3 -m analytics.scripts.refresh.plan_series_refresh --all
python3 -m analytics.scripts.refresh.plan_series_refresh --status ongoing
python3 -m analytics.scripts.refresh.plan_series_refresh --include-ended --limit 20
```

Refresh import behavior:

- Series lifecycle metadata is series-level only.
- It does not create episode pages or season pages.
- Valid TMDb refresh previews can update existing series `content.status`.
- Season summaries distinguish released seasons from announced/upcoming seasons.
- Frontend lifecycle panels and series timing callouts depend on refreshed lifecycle metadata.

## 9. Ratings Pipeline

### TMDb rating pairs

Use the ratings importer independently from metadata, series, video and availability
refreshes. The historical processed metadata preview is no longer an import input.
A default preview reads original detail JSON and matching collection sidecars under
`analytics/raw/tmdb`. It makes no network calls and runs in a read-only transaction
on the verified local development database. Run from the repository root.

```bash
umask 077
mkdir -p "$HOME/Library/Application Support/InsightStream"
R="$(mktemp -d "$HOME/Library/Application Support/InsightStream/ratings-XXXXXXXX")"
python3 -B -m analytics.scripts.ingestion.import_content_ratings_from_preview \
  --review "$R/catalog.json"
python3 -B -m analytics.scripts.ingestion.import_content_ratings_from_preview \
  --content-id 15 --content-id 19 --content-id 84 --review "$R/selected.json"
```

Each review path must be new and outside Git. Review `rows`, `counts`, `flags` and
the printed `approval_sha256`. This digest covers canonical JSON, including source
checksums, identities, existing TMDb rows and the other scoring inputs in scope.
It differs from a file checksum. Confirm the latest approvals for this exact scope.

Require agreement on movie/TV namespace, ID, title, year, movie IMDb ID, request signature,
HTTP success, response hash and a timezone-aware collection time. Scores must be
positive, at most 10 and fit three decimals. Counts must be positive integers.
Both values come from one response. Older verified snapshots and legacy sidecars
without a response hash are excluded. Never backfill that hash from today's file.
A newer verified identical pair may advance freshness. Same-time disagreement,
invalid evidence and identity conflicts require investigation or a narrower scope.
Review any vote decrease or absolute rating movement of at least 0.3 before using
`--acknowledge-outliers`.

For a separately authorized live check, supply one to five unique content IDs,
a **new** directory under the private review location and a configured TMDb token.
Only `--collect` requests TMDb details, with at most one transport retry per ID.
It writes private evidence and previews only. Preserve partial results if it fails.

```bash
python3 -B -m analytics.scripts.ingestion.import_content_ratings_from_preview \
  --collect --cache-dir "$R/live" --content-id 84 --content-id 116 --review "$R/live.json"
```

After independent approval only, pause other writers, create a fresh restore-verified
backup and set `MANIFEST` to its printed path. Set `APPROVED` to the reviewed digest
for **selected.json**. The following example uses the three cached IDs above.
For a live review, substitute its exact ID list, review file, digest and
`--cache-dir "$R/live"` throughout, omitting `--collect`.

```bash
python3 -B backend/scripts/local_database.py backup
python3 -B -m analytics.scripts.ingestion.import_content_ratings_from_preview \
  --content-id 15 --content-id 19 --content-id 84 --review "$R/selected.json" \
  --apply --confirm-database insightstream_db --backup-manifest "${MANIFEST:?}" \
  --approval-sha256 "${APPROVED:?}"
python3 -B -m analytics.scripts.ingestion.import_content_ratings_from_preview \
  --content-id 15 --content-id 19 --content-id 84 --review "$R/after.json"
python3 -B backend/scripts/local_database.py fingerprint
```

Apply checks the backup against development, locks identities and ratings, rebuilds
the plan and verifies convergence within one transaction. Stop on drift and review
again. Check for unchanged pairs in the new preview, and compare unaffected table
and non-TMDb source fingerprints with the pre-apply evidence. Do not replay a
previous approval after database changes.

### Reviewed IMDb snapshot

The December import is complete. The importer requires an explicit file. Check
the private `analytics/datasets/imdb/PREFERRED.md` and the decompressed December
SHA-256 `aa1907aa431856eddd3cbf554c1ec77df01d3a429061b831610fefdfd73ac248`.
For the next approved snapshot use a new dated path and pass December as
`--previous-file`. Keep the June original as evidence.

Run from the repository root. Store the decompressed official TSV and its
earlier revision separately. The example uses the December 14 local acquisition
time in UTC. Change the path and timestamp for a different download and confirm
the origin independently. The TSV has no publication timestamp. The June file
is historical evidence. The private review includes both file hashes, source
registry, current IMDb records, identity evidence, proposed values and flags.

```bash
umask 077
REVIEW_DIR="$(mktemp -d "$HOME/Library/Application Support/InsightStream/ratings-XXXXXXXX")"
FILE=analytics/datasets/imdb/snapshots/2026-12-14/title.ratings-3.tsv
OLD=analytics/datasets/imdb/title.ratings.tsv
WHEN=2026-12-14T13:43:31Z
shasum -a 256 "$OLD" "$FILE"
python3 -m analytics.scripts.ingestion.import_imdb_ratings \
  --ratings-file "$FILE" --previous-file "$OLD" --downloaded-at "$WHEN" \
  --confirm-official-source --review "$REVIEW_DIR/imdb.json"
```

The default transaction is read-only on the verified local development database.
The review file must be new and outside the repository. Stop for malformed IDs,
duplicate rows, wrong scales, invalid votes, unexpected counts, type/year mismatches
or stale/conflicting evidence. Exact IMDb IDs are checked against the matching
movie/TV TMDb cache. A missing TSV row never deletes data. The chosen snapshot
supplies both rating and vote count. No maximum or cross-snapshot mixing is used.

Inspect the proposed changes and flags. An absolute shift of at least 0.3/10
or any vote decrease against current or earlier data requires explicit review.
This threshold is an operator review rule. A change alone does not prove error.
Only use `--acknowledge-outliers` if every flagged ID was reviewed and approved.

### Later IMDb application after permission and separate approval

Stop other writers and create a restore-verified backup. Set `MANIFEST` to the
printed manifest path, `APPROVED` to the independently approved preview digest,
and `USE` to `individual-personal-noncommercial` only when that accurately
describes the use, or to `licensed` with appropriate authorization. The flags
are operator attestations. They do not grant rights. If any decision is pending,
remain in preview mode. Use the exact preview inputs above.

```bash
python3 backend/scripts/local_database.py backup
# After successful restore verification and setting the reviewed variables
python3 -m analytics.scripts.ingestion.import_imdb_ratings \
  --ratings-file "$FILE" --previous-file "$OLD" --downloaded-at "$WHEN" \
  --confirm-official-source --review "$REVIEW_DIR/imdb.json" \
  --apply --confirm-database insightstream_db --backup-manifest "${MANIFEST:?}" \
  --approval-sha256 "${APPROVED:?}" --confirm-usage "${USE:?}" --acknowledge-outliers
python3 -m analytics.scripts.ingestion.import_imdb_ratings \
  --ratings-file "$FILE" --previous-file "$OLD" --downloaded-at "$WHEN" \
  --confirm-official-source --review "$REVIEW_DIR/after.json"
python3 backend/scripts/local_database.py fingerprint
```

Apply requires a matching private restore-verified development backup within
24 hours. The importer locks the catalog and source identities against changes,
recomputes the review, checks its digest and executes one transaction. Drift
requires a new review. Repeating preview after a successful December import
should show 200 unchanged IMDb rows. Compare unaffected table fingerprints and
TMDb/Letterboxd rows separately. Only IMDb rows in `content_ratings` and the
corresponding insert sequence should change. The legacy `ratings` table is
separate. Use synthetic records with the protected runner for regression tests.

### Other sources and permissions

- [IMDb datasets](https://developer.imdb.com/non-commercial-datasets/) and
  [software use](https://help.imdb.com/article/imdb/general-information/can-i-use-imdb-data-in-my-software/G5JTRESSHJBBHTGX)
  limit the database exception to individual personal non-commercial use.
  Include the specified acknowledgement, “Information courtesy of IMDb
  (https://www.imdb.com). Used with permission.” Confirm terms before use.
  Team sharing, public display, resale, redistribution and commercial products
  need separate clearance. Keep data, derived previews and comparisons private.
- [TMDb requirements](https://developer.themoviedb.org/docs/faq) include the
  approved logo and specified notice in About or Credits for non-commercial
  API use. Check commercial licensing and redistribution separately. The
  TMDb ratings importer uses original collection evidence. File modification
  times and preview generation times cannot establish source freshness.
- [Letterboxd terms](https://letterboxd.com/legal/terms-of-use/) restrict automated
  collection. [API access](https://letterboxd.com/api-beta/access/) is by request.
  A third-party dataset license does not establish rights to the underlying
  content. Hold all imports and publication until use, attribution and collection
  dates are verified. A preview generation date cannot substitute for
  `source_collected_at`. The CLI requires `--confirm-licensed-source` on apply.
  Use `--include-ambiguous` only in dry runs. Never synthesize a source time.
  The existing June preview covers 80 movies. For inspection use
  `python3 -m analytics.scripts.ingestion.import_letterboxd_ratings_from_preview --include-ambiguous`
  with the local database environment configured. It cannot authorize writes.
  Only licensed, dated film aggregates can supply `letterboxd_rating` and
  optional `letterboxd_rating_count` from one record. Never substitute
  `mean_rating` or `num_ratings`. Verify both external IDs, film URL, title,
  year and directors. A new snapshot cannot erase a known count. No series
  or written reviews. Historical snapshots have unknown counts. The movie
  card omits missing counts and retains the original scale. Letterboxd has
  zero scoring weight. No [provider embed](https://letterboxd.com/about/embed-our-ratings/)
  loads in the application.

Health check flags:

```bash
python3 -m analytics.scripts.audits.check_ingestion_health --expect-imdb
python3 -m analytics.scripts.audits.check_ingestion_health --expect-letterboxd
python3 -m analytics.scripts.audits.check_ingestion_health --expect-tmdb-keywords
python3 -m analytics.scripts.audits.check_ingestion_health --expect-imdb --expect-letterboxd --expect-tmdb-keywords
```

## 10. TMDb Keywords Preview and Import Workflow

TMDb keywords are structured provider tags for movies and TV/series. The preview and normalized raw-keyword import layers are implemented for future source-signal work.

Keyword presence is weak evidence, not proof. Missing keywords are not proof that a trait is absent. The preview workflow does not fetch reviews and does not write to the database. The importer stores raw TMDb keywords only; it does not create source signals, expose keywords through the API, or update the frontend.

### Full Preview With Retry Target Generation

```bash
python3 -m analytics.scripts.ingestion.build_tmdb_keywords_preview \
  --write-retry-targets analytics/config/tmdb_keywords_retry_targets.json
```

This fetches movie and TV/series keywords using stored TMDb IDs and writes:

```text
analytics/processed/tmdb_keywords/tmdb_keywords_preview.json
analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_report.json
```

Request retries are enabled by default. `--max-retries 2` means one initial attempt plus two retries. Transient failures include timeout, connection error, HTTP `429`, and temporary `500`/`502`/`503`/`504` responses.

### Retry Failed Titles Only

```bash
python3 -m analytics.scripts.ingestion.build_tmdb_keywords_preview \
  --target-file analytics/config/tmdb_keywords_retry_targets.json \
  --output analytics/processed/tmdb_keywords/tmdb_keywords_retry_preview.json \
  --report-output analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_retry_report.json
```

### Merge Retry Results Into Main Preview/Report

```bash
python3 -m analytics.scripts.ingestion.merge_tmdb_keywords_retry_preview \
  --main-preview analytics/processed/tmdb_keywords/tmdb_keywords_preview.json \
  --main-report analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_report.json \
  --retry-preview analytics/processed/tmdb_keywords/tmdb_keywords_retry_preview.json \
  --retry-report analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_retry_report.json \
  --retry-targets analytics/config/tmdb_keywords_retry_targets.json \
  --cleanup-temp
```

The merge helper:

- replaces failed main rows with successful retry rows by `content_id`;
- recalculates counters and keyword summaries;
- removes resolved errors;
- never deletes final main preview/report;
- removes temporary retry/backup artifacts with `--cleanup-temp` after a clean merge.

Final main keyword files:

```text
analytics/processed/tmdb_keywords/tmdb_keywords_preview.json
analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_report.json
```

Temporary retry/backup files:

```text
analytics/config/tmdb_keywords_retry_targets.json
analytics/processed/tmdb_keywords/tmdb_keywords_retry_preview.json
analytics/processed/tmdb_keywords/tmdb_keywords_preview.before_retry_merge.json
analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_retry_report.json
analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_report.before_retry_merge.json
```

After a clean merge, only the main preview/report should remain.

### Verify Final Keyword Report

```bash
python3 - <<'PY'
import json
from pathlib import Path

report = json.loads(Path("analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_report.json").read_text())

for key in [
    "total_titles_selected",
    "successful_fetches",
    "failed_fetches",
    "titles_with_keywords",
    "titles_with_zero_keywords",
    "total_keywords_fetched",
    "unique_keywords",
    "overall_keyword_coverage_percent",
]:
    print(f"{key}: {report.get(key)}")

print("errors:", report.get("errors"))
PY
```

Expected clean state for the current 150-title keyword preview:

```text
total_titles_selected: 150
successful_fetches: 150
failed_fetches: 0
titles_with_keywords: 150
errors: []
```

### Import Keywords From Preview

Review the keyword import dry-run first:

```bash
python3 -m analytics.scripts.ingestion.import_tmdb_keywords_from_preview
```

Apply the import only after reviewing the dry-run:

```bash
python3 -m analytics.scripts.ingestion.import_tmdb_keywords_from_preview --apply
```

Run one more dry-run after apply to confirm idempotency:

```bash
python3 -m analytics.scripts.ingestion.import_tmdb_keywords_from_preview
```

Useful batch-safe options:

```bash
python3 -m analytics.scripts.ingestion.import_tmdb_keywords_from_preview --content-type movie
python3 -m analytics.scripts.ingestion.import_tmdb_keywords_from_preview --content-id 123
python3 -m analytics.scripts.ingestion.import_tmdb_keywords_from_preview --only-content-ids-file analytics/config/some_content_ids.json
```

Importer behavior:

- upserts keyword source `tmdb`;
- upserts TMDb provider keywords by `external_keyword_id`;
- upserts content-keyword relationships by `content_id`, internal `keyword_id`, and source;
- tracks `first_seen_at`, `last_seen_at`, `fetched_at`, `source_preview_generated_at`, `import_run_id`, and `import_report_path`;
- skips failed preview rows;
- dedupes repeated keyword rows per title;
- does not delete or stale-mark missing keywords in v1;
- does not create `source_signals`;
- does not update backend API/frontend display.

The importer writes a dry-run/apply report:

```text
analytics/processed/tmdb_keywords/run_reports/tmdb_keywords_import_report.json
```

### Build Keyword-to-Signal Mapping Preview

The keyword-to-signal preview layer converts imported raw TMDb keywords into local, product-friendly watch guidance previews. It can also use local metadata fallback and curated title overrides for weak keyword-only profiles. It does not create `source_signals` tables, change backend APIs, or update the frontend.

Before changing mappings, generate the deterministic review dataset:

```bash
python3 -m analytics.scripts.source_signals.build_unmapped_keyword_review
```

The three mapping-review files have separate ownership:

- `analytics/config/source_signal_keyword_mapping.json` is the runtime source of truth used by preview/import code.
- `analytics/config/source_signal_keyword_review_decisions.json` is the tracked human-curation record containing classification, rationale, confidence, exact proposed mappings, and its supported runtime mapping version.
- `analytics/processed/source_signal_reviews/source_signal_unmapped_keyword_review.json` is a generated, ignored report. It combines database statistics, runtime status, and curated decisions; it is not an input to preview/import.

The report covers the top 100 unmapped keywords, every unmapped keyword affecting at least three titles, and keywords materially affecting low-coverage titles. The builder validates exact decision/config parity and uses an explicit PostgreSQL read-only transaction. Locations, franchise names, awards, and lifecycle markers are classified but are not forced into viewing-signal dimensions. To show real before/after transitions, supply a retained baseline config:

```bash
python3 -m analytics.scripts.source_signals.build_unmapped_keyword_review \
  --baseline-mapping-file /path/to/baseline-source-signal-mapping.json
```

Without a baseline, before-state fields remain not evaluated. Scripts do not invent semantic decisions.

Default preview:

```bash
python3 -m analytics.scripts.source_signals.build_keyword_signal_preview
```

Include internal keyword/evidence debug details:

```bash
python3 -m analytics.scripts.source_signals.build_keyword_signal_preview \
  --include-debug \
  --output analytics/processed/source_signals/debug/source_signal_preview_debug.json \
  --report-output analytics/processed/source_signals/debug/source_signal_preview_debug_report.json
```

Preview a small movie sample:

```bash
python3 -m analytics.scripts.source_signals.build_keyword_signal_preview \
  --content-type movie \
  --limit 20 \
  --output analytics/processed/source_signals/debug/source_signal_preview_movie_limit_20.json \
  --report-output analytics/processed/source_signals/debug/source_signal_preview_movie_limit_20_report.json
```

Partial/debug runs using `--limit`, `--content-type movie`, `--content-type series`,
`--content-id`, `--only-content-ids-file`, or `--include-debug` must pass both
`--output` and `--report-output`. This prevents local QA samples from overwriting the
full-catalog preview/report.

The preview script reads:

```text
analytics/config/source_signal_keyword_mapping.json
analytics/config/source_signal_title_overrides.json
```

It writes local-only processed outputs:

```text
analytics/processed/source_signals/source_signal_preview.json
analytics/processed/source_signals/run_reports/source_signal_preview_report.json
```

Preview behavior:

- reads imported TMDb keywords from `keyword_sources`, `provider_keywords`, and `content_keywords`;
- applies the curated keyword-to-signal mapping config, currently `2026-07-22-v2.3`;
- applies curated title overrides, currently `2026-07-02-v3.1`, for known weak or misleading keyword-only previews;
- uses local genre metadata fallback only when keyword-derived signals are weak;
- excludes noisy keywords from user-facing guidance;
- suppresses spoiler-unsafe keywords from user-facing guidance;
- generates technical signal objects plus natural `watch_guidance`;
- uses deterministic phrase rules to avoid raw-keyword phrasing such as awkward viewer labels or generic filler copy;
- reports mapping quality diagnostics such as source counts, count-plus-detail rows for fallback/override/keyword-only titles, low-signal rows, one-signal rows, bad primary identities, semantic QA rows, override candidates, and high-value unmapped candidates;
- reports `preview_generator_version` and `semantic_qa_version`, currently `2026-07-02-v3.2.1`;
- flags generic or semantically conflicting watch-feel output for curated review without failing the preview run;
- hides raw keywords unless `--include-debug` is passed;
- writes local preview/report JSON only;
- does not call TMDb, fetch reviews, scrape, write DB rows, or update frontend/API behavior.

### Import Source Signal Storage

The source-signal storage importer reads the generated preview/report and writes current source signals plus productized watch guidance into backend storage tables. It remains backend/storage only: no content-detail API field or frontend display is added by this step.

Dry-run:

```bash
python3 -m analytics.scripts.source_signals.import_source_signals_from_preview
```

Write:

```bash
python3 -m analytics.scripts.source_signals.import_source_signals_from_preview --write
```

Idempotency check:

```bash
python3 -m analytics.scripts.source_signals.import_source_signals_from_preview
python3 -m analytics.scripts.source_signals.import_source_signals_from_preview --write
```

Importer behavior:

- dry-run by default, with no DB writes;
- reports inserted, removed and unchanged signals per title, and separates semantic updates from mapping-version-only and provenance-only updates;
- gives every removal a concrete identity, rationale, removal type, and replacement signal when ranking displacement applies;
- `--write` creates one `source_signal_import_runs` row and upserts current rows in `content_source_signals` and `content_watch_guidance`;
- imports only content IDs present in the selected preview scope;
- does not touch content IDs outside the selected preview;
- hard-deletes obsolete source signals only for selected content IDs;
- preserves mapping, override, preview-generator, and semantic-QA versions;
- blocks writes when semantic QA counts are non-zero unless `--allow-semantic-qa-issues` is passed;
- blocks partial preview writes unless `--allow-partial-preview` is passed;
- stores `storage_ready = true` and `frontend_ready = false` by default;
- writes generated import reports under `analytics/processed/source_signals/run_reports/`, which remain local-only and ignored.

### Source Signal Decision Layer API

The backend content detail response now includes a nullable `decision_layer` object when stored source-signal guidance exists. Frontend display should consume the compact `decision_layer.display` contract rather than raw source-signal internals.

The decision layer:

- reads `content_watch_guidance` and active `content_source_signals`;
- returns `display`, the authoritative compact frontend-facing object with the runtime-derived `primary_insight`, grouped profile labels, and supporting facts;
- returns a compatibility `watch_profile` whose public `watch_feel` is the same Formatter v2 sentence, plus sanitized `chips`, `best_for`, and `consider_first`;
- returns compact `decision_support` copy with headline, reasons, and cautions;
- returns `signal_quality`, including `storage_ready`, `frontend_ready`, `has_watch_guidance`, and `has_source_signals`;
- filters or rewrites mechanical labels such as platform/viewer chips before they reach the public API;
- applies global display-quality cleanup so weak labels, identity-like themes, repeated investigation phrasing, repeated dark/intense phrasing, platform-as-identity labels, and blocked technical terms do not reach `decision_layer.display`;
- applies dominant-identity rules so stronger story forms such as prison drama, neo-noir crime thriller, historical crime drama, satirical sci-fi anthology, action-crime investigation, political-action mystery, psychological survival thriller, sci-fi mystery, and mythic superhero mystery can beat weaker labels like `Crime story`, `Assassin story`, or `Corruption story`;
- uses deterministic overview-assisted fallback cues only for compact classification, not freeform summary generation;
- fills missing compact themes from reusable context families such as historical/war drama, World War II/Holocaust/occupation context, gangster crime, heist/spy stories, investigation/conspiracy stories, space survival, political conflict, multiverse family stories, romance/disaster, and coming-of-age memory dramas;
- selects `consider_first` copy from specific signal context such as sustained tension, darker subject matter, emotional weight, eerie tone, slow-burn pacing, or dense/unusual structure instead of relying on generic caution text;
- ranks and deduplicates identity, theme, feel, pace, and `best_for` labels before building the compact profile;
- does not expose raw TMDb keywords, mapping versions, source names, or provider payloads by default;
- lets Insight Summary use stored watch guidance for richer deterministic copy while keeping metadata/rating/availability fallback behavior;
- keeps platform names in explicit Access signals rather than watch-profile identity labels.

`decision_layer.display` is the frontend-preferred contract because it avoids repeating sentence-style `watch_profile`, `decision_support`, and `insight_summary` copy across multiple UI blocks. Older `watch_profile` and `decision_support` fields remain available for backward compatibility.

Backend display examples such as sci-fi heist, political dark fantasy, kitchen workplace drama, prison drama, satirical sci-fi anthology, and psychological survival thriller are covered as regression tests for global rules. They should not be treated as title-by-title copywriting. Future catalog batches should use preview QA and API review to identify weak mapped labels, then improve shared mapping/cleanup rules before adding one-off overrides.

Preferred display shape:

```json
{
  "primary_insight": "A surreal sci-fi heist exploring memory and identity.",
  "profile": {
    "identity": ["Sci-fi heist"],
    "themes": ["Memory and identity"],
    "feel": ["Surreal", "Thoughtful"],
    "pace": "Plot-driven and puzzle-like",
    "best_for": ["Heist stories", "Stories about memory and identity"],
    "consider_first": ["May feel complex on first watch."]
  },
  "supporting_facts": [
    {"label": "Audience", "value": "86/100 from 2 scoring sources"},
    {"label": "Access", "value": "Streaming in India"}
  ]
}
```

`frontend_ready` remains a data-quality flag. It is returned so the future frontend can decide whether to show, hide, or label the section, but it does not block backend/dev integration.

The legacy `summary` object may still appear in detail responses for backward compatibility. New frontend work should prefer `ratings`, `insight_summary`, `availability`, and `decision_layer.display` for decision-support UI.

### Homepage Sections API

`GET /content/home` provides the backend contract for the future homepage redesign. It is read-only and uses only local database data: catalog metadata, rating summaries, availability, source-signal labels, and stored watch guidance. It does not call external providers and does not use personalized recommendation logic yet.

The response includes a hero block and exactly these sections, in order:

1. `weekly_picks`
2. `top_rated`
3. `recent_releases`
4. `mood_pace`
5. `platform_picks`
6. `binge_worthy_series`

Refresh behavior is deterministic:

- `weekly_picks` uses ISO year/week rotation from a bounded high-quality pool.
- `top_rated`, `mood_pace`, `platform_picks`, and `binge_worthy_series` use daily deterministic rotation.
- `recent_releases` does not rotate artificially; it orders movies by release date and series by available freshness metadata such as next/last episode or last-air dates, then score/source strength, then title.

The daily and weekly seeds use the Asia/Kolkata calendar date boundary, matching the current India-focused availability region. Tests can still inject a reference date so homepage refresh behavior remains deterministic and deployment-safe.

Homepage cards are poster-led. Candidate queries for every homepage section require `poster_url` so future frontend rails do not receive posterless cards. Mood/pace buckets use positive source-signal matches plus conflict exclusions, with `light_comfort` intentionally strict so darker or intense titles do not leak into light-watch discovery. Platform buckets are curated to recognizable homepage labels such as Netflix, Prime Video, JioHotstar, Apple TV+, and YouTube when present in the local database. Standalone endpoints such as `/content/top-rated`, `/content/recent`, `/content/discover`, and `/platforms` keep their existing behavior.

The endpoint is designed for catalog growth:

- no `ORDER BY RANDOM()`;
- no full-catalog Python filtering for section selection;
- bounded candidate pools per section or bucket;
- batched card enrichment for platforms and source-signal labels;
- duplicate content IDs are prevented inside each simple section or bucket;
- existing content, rating, availability, and source-signal indexes cover the current 1,000-title target without additional schema changes.

Existing endpoints such as `/content/top-rated`, `/content/recent`, and `/content/discover` remain available. The homepage endpoint is recommendation-ready, but personalized recommendations and frontend rendering are future work.

### Decision Display Quality Audit

The decision display audit checks catalog-wide `decision_layer.display` quality using the same backend content detail service that powers the API. It is read-only and writes local-only QA reports.

Run the full catalog audit:

```bash
python3 -m analytics.scripts.audits.audit_decision_display_quality
```

Audit one title or a batch:

```bash
python3 -m analytics.scripts.audits.audit_decision_display_quality --content-id 6
python3 -m analytics.scripts.audits.audit_decision_display_quality --content-type movie --limit 50 --offset 0
```

Useful failure gates for CI-like local checks:

```bash
python3 -m analytics.scripts.audits.audit_decision_display_quality \
  --fail-on-critical \
  --fail-under-score 80
```

Generated reports:

```text
analytics/processed/source_signals/decision_display_quality_report.json
analytics/processed/source_signals/decision_display_quality_report.csv
analytics/processed/source_signals/run_reports/decision_display_quality_summary.json
```

The detailed JSON contains per-title `display_quality_score`, `grade`, `display_ready`, `review_required`, issue rows, and suggested next steps. The CSV is spreadsheet-friendly and uses pipe-separated cells for multi-value fields such as identity, themes, feel, best-for labels, and supporting facts. The summary report includes grade counts, issue counts by code/severity, weakest titles, top issue examples, and content-type breakdowns.

Scoring starts from 100 and subtracts deterministic penalties:

- critical issue: -35
- high issue: -20
- medium issue: -10
- low issue: -4

Grades:

- `excellent`: 90-100
- `good`: 80-89
- `needs_review`: 60-79
- `blocked`: below 60 or any critical issue

Use the audit to answer which titles are safe to show, which need review, which bad phrases still appear, and whether the next fix belongs in backend display rules, keyword mapping, source-signal quality, metadata enrichment, or a curated override. Regenerate the reports after backend display-rule or mapping changes to compare before/after counts. Generated audit reports remain local-only and should not be committed.

The audit casing checks allow known proper phrases and compact entertainment tokens such as `World War II`, `World War I`, `Sci-fi`, `Post-apocalyptic`, `AI`, `TV`, `PG-13`, and `TV-MA`, while still flagging awkward title-case labels such as `Historical Crime Drama`. Backend display cleanup normalizes public `best_for` labels such as `Post-apocalyptic World` into product copy like `Post-apocalyptic worlds`.

### Source Signal Mapping Quality Audit

The source signal mapping audit checks the deeper data layer behind `decision_layer.display`. It is read-only and inspects stored raw provider keywords, active source-signal dimensions, watch-guidance fallback flags, genre/subgenre enrichment opportunities, compact rating/access support context, and the current compact display output.

Run the full catalog audit:

```bash
python3 -m analytics.scripts.audits.audit_source_signal_mapping_quality
```

Audit one title or a batch:

```bash
python3 -m analytics.scripts.audits.audit_source_signal_mapping_quality --content-id 6
python3 -m analytics.scripts.audits.audit_source_signal_mapping_quality --content-type movie --limit 50 --offset 0
```

Useful failure gates for CI-like local checks:

```bash
python3 -m analytics.scripts.audits.audit_source_signal_mapping_quality \
  --fail-on-critical \
  --fail-under-score 80
```

Generated reports:

```text
analytics/processed/source_signals/source_signal_mapping_quality_report.json
analytics/processed/source_signals/source_signal_mapping_quality_report.csv
analytics/processed/source_signals/run_reports/source_signal_mapping_quality_summary.json
```

The detailed JSON contains per-title `mapping_quality_score`, `grade`, `mapping_ready`, `review_required`, signal dimensions present/missing, genre quality, fallback dependency, unmapped keyword opportunities, issue rows, and suggested next steps. The CSV is spreadsheet-friendly and uses pipe-separated cells for multi-value fields such as genres, dimensions, labels, and issue codes.

Use this audit differently from the decision display audit:

- `audit_decision_display_quality.py` answers whether the current public compact display is safe and polished enough to show.
- `audit_source_signal_mapping_quality.py` answers whether the underlying source-signal mappings are rich, specific, and scalable enough for future homepage sections, recommendations, reviews, and catalog expansion.

The mapping audit is intentionally read-only and calibrated for practical QA:

- Missing `content_caution_proxy` is currently an informational, future-facing diagnostic. Stronger intense/horror/dark-thriller contexts can still receive a meaningful caution-proxy warning.
- Backend display fallback is diagnostic unless it appears to compensate for sparse stored mappings or missing identity/theme/feel dimensions.
- Common useful labels such as `Tense`, `Suspenseful`, `Action-heavy`, `Emotional`, `Fast-paced`, `Slow-burn`, and `Darkly funny` are not treated as weak merely because they appear often.
- Genre/subgenre suggestions use stricter evidence checks, especially for war/combat labels, to avoid noisy future-work warnings.

Source Signal Mapping Improvements v1 adds reusable keyword rules for slow-burn pacing, tension/suspense mood, survival/escape themes, absurd/dark-comedy tone, war/human-cost/duty themes, space-survival sci-fi, post-apocalyptic survival, kitchen workplace drama, investigation/spy/crime expectations, AI/technology-and-society themes, and future-society/mythic sci-fi cues. It also replaces weak public labels such as `Heavier watch`, `Bleak mood`, and `Complex story` with more specific product labels.

Source Signal Mapping Improvements v2 tightens mapping-config hygiene and adds reusable rules for family/emotional character drama, coming-of-age/emotional-growth stories, workplace comedy/drama, supernatural mystery, political/crime/survival drama, historical/war context, nature documentary tone, romantic disaster drama, and mythology/identity-led superhero mystery. Config entries should keep declared `dimensions` aligned with their actual signal dimensions, avoid empty signal arrays, and avoid technical or viewer-style public labels.

Source Signal Mapping Improvements v2.1 is a targeted cleanup for the remaining weak stored-signal cases. It adds reusable period/hotel/caper, social-satire, creature-adventure, superhero-team, mythic/supernatural, brisk-investigation, action-crime, royal-power, and caper texture cues. It also tightens subgenre opportunity detection so `Kitchen workplace drama`, `Space survival sci-fi`, `Serial-killer investigation`, `Political dark fantasy`, `Mythic superhero mystery`, and war/combat candidates require concrete source evidence rather than a single vague keyword or display fallback text.

After editing `analytics/config/source_signal_keyword_mapping.json`, regenerate and verify the storage-backed quality layer:

```bash
python3 -m analytics.scripts.source_signals.build_keyword_signal_preview
python3 -m analytics.scripts.source_signals.import_source_signals_from_preview --write
python3 -m analytics.scripts.audits.check_ingestion_health --expect-imdb --expect-letterboxd --expect-tmdb-keywords --expect-source-signals
python3 -m analytics.scripts.audits.audit_source_signal_mapping_quality
python3 -m analytics.scripts.audits.audit_decision_display_quality
```

Generated mapping-quality reports remain local-only and should not be committed. Use them to prioritize mapping-config updates, genre enrichment, curated title overrides, raw keyword coverage, backend display rules, or metadata enrichment.

## 11. Output Artifact Policy

Tracked or reviewable processed artifacts depend on the repo's current data-artifact convention. In general:

- Raw TMDb files under `analytics/raw/tmdb/` are ignored.
- Local IMDb dataset files under `analytics/datasets/imdb/` are ignored.
- Local Letterboxd dataset files under `analytics/datasets/letterboxd/` are ignored.
- Temporary keyword retry target files are ignored.
- Temporary keyword retry preview/report files are ignored.
- Temporary before-retry-merge backup files are ignored.
- Source-signal preview outputs under `analytics/processed/source_signals/` are local-only.
- Final processed previews/reports may be kept locally for analysis or committed only when intentionally useful for the project state.

Ignored paths include:

```text
analytics/datasets/imdb/
analytics/datasets/letterboxd/
analytics/config/tmdb_keywords_retry_targets.json
analytics/processed/tmdb_keywords/*_retry_preview.json
analytics/processed/tmdb_keywords/*.before_retry_merge.json
analytics/processed/tmdb_keywords/run_reports/*_retry_report.json
analytics/processed/tmdb_keywords/run_reports/*.before_retry_merge.json
analytics/processed/source_signals/
```

Do not commit API keys, tokens, downloaded provider datasets, or raw review text.

## 12. Health Checks and Verification

Read-only ingestion health check:

```bash
python3 -m analytics.scripts.audits.check_ingestion_health \
  --expect-imdb \
  --expect-letterboxd \
  --expect-tmdb-keywords \
  --expect-source-signals
```

Strict mode:

```bash
python3 -m analytics.scripts.audits.check_ingestion_health \
  --strict \
  --expect-imdb \
  --expect-letterboxd \
  --expect-tmdb-keywords \
  --expect-source-signals
```

Backend tests:

```bash
# Pure smoke checks from the repository root; no PostgreSQL required.
python3 backend/scripts/run_tests.py --unit-only -q
```

Use a **new migration-fixture sandbox** to leave routine test data untouched. Follow [the protected test commands](backend_testing.md#run-tests);
do not use bare pytest or run tests against development.

Frontend build:

```bash
cd frontend
npm run test:availability
node --test tests/ratings-display.test.mjs
npm run typecheck
npm run build
```

Useful database spot checks:

```sql
SELECT COUNT(*) FROM content;

SELECT source_name, COUNT(*)
FROM external_ids
GROUP BY source_name
ORDER BY source_name;

SELECT rs.source_name, COUNT(*)
FROM content_ratings cr
JOIN rating_sources rs ON rs.id = cr.rating_source_id
GROUP BY rs.source_name
ORDER BY rs.source_name;

SELECT COUNT(*) FROM content_availability;
SELECT COUNT(*) FROM content_certifications;
SELECT COUNT(*) FROM people;
SELECT COUNT(*) FROM content_people;
SELECT COUNT(*) FROM provider_keywords;
SELECT COUNT(*) FROM content_keywords;
```

## 13. Current Known Keyword Findings

The current keyword preview has strong coverage across the current 150-title catalog after retry merge.

Useful repeated keywords include:

- dystopia
- suspenseful
- murder
- dark comedy
- artificial intelligence
- serial killer
- space
- detective
- survival
- investigation
- revenge
- time travel
- space opera
- murder mystery
- coming of age

Noisy or generic keywords exist and must be filtered:

- based on novel or book
- sequel
- aftercreditsstinger
- duringcreditsstinger
- woman director
- remake
- spin off

Keyword presence is weak evidence, not proof. Missing keyword is not proof of absence.

## 14. Planned Next Ingestion Tasks

These are future tasks, not implemented:

1. Review the v3 keyword-to-signal preview output and continue refining mapping/fallback/override quality.
2. Continue backend display-quality polish from stored source signals.
3. Continue frontend polish around the compact `decision_layer.display` contract.
4. Improve frontend Insight Summary presentation from source signals.
6. Later add review-derived signals after source/legal policy is clear.
7. Later add LLM-assisted summaries from approved stored signals.

## 15. Catalog Expansion Baseline

Before selecting or importing an expansion wave, run the database-only baseline:

```bash
python3 -m analytics.scripts.audits.audit_catalog_expansion_readiness
```

The audit reuses current video and series refresh decision functions but never
executes a refresh. It measures canonical metadata, raw keywords, mapped source
signals, videos/fetch state, discovery-filter coverage, and deterministic
recommendation candidate density. Reports are generated beneath the ignored
`analytics/processed/catalog_audits/` directory. See
`docs/catalog_expansion_readiness.md` for metric definitions, strict-mode
behavior, and the distinction between real-catalog performance observations and
future synthetic load testing.

Catalog and source-signal audits reuse the same versioned keyword-normalization
helper as the keyword-to-signal preview. Stored provider names, stored normalized
names, mapping keys, exclusions, and spoiler-unsafe terms therefore receive the
same punctuation and separator normalization before coverage is calculated.

## 16. Decision Insight Formatter v2

See `docs/decision_insight_formatter_v2.md` for the authoritative end-to-end
runtime, safety, versioning, audit, and debugging contract. This section records
only the ingestion boundary.

The expansion path for Batch 8 and later is:

```text
raw keyword import
-> source-signal mapping preview
-> reviewed source-signal import
-> structured signals/guidance in PostgreSQL
-> content details request
-> Formatter v2 plan, validation, and rendering
-> display-quality audit
```

No sentence migration or manually stored `primary_insight` is required for a
new title. The formatter performs no SQL itself; the source-signal service
passes already-loaded signals, guidance, genres, ratings, credits, and content
metadata. A formatter code change therefore takes effect on the next details
request and does not require rewriting `content_watch_guidance`.

The stored `content_watch_guidance.watch_feel` column remains ingestion
provenance and a legacy structured-guidance input, not public presentation
authority. The details response derives one Formatter v2 sentence and reuses it
for `display.primary_insight`, compatibility `watch_profile.watch_feel`,
decision support, and Insight Summary. The frontend reads
`decision_layer.display.primary_insight`.

Active signal reads derive an internal `spoiler_safe` flag from the existing
signal provenance payload. Formatter planning, profile construction, public
chips, and compatibility copy all exclude unsafe rows; the internal flag is
not part of the public signal contract. Preview generation remains the first
line of defense and never emits spoiler-unsafe mappings as active signals.

The concise decision-support headline is rendered from the validated Insight
Plan identity and modifier, not parsed from `primary_insight`. Unified ratings
can contain audience, critic, theatrical, or internal sources: audience
backing language requires at least two included audience sources, while mixed
or unknown source composition uses cross-source rating language. Rating
provenance remains available in supporting facts and Insight Summary, not the
content-focused primary insight. Documentary genre combinations are resolved
before fictional war/history drama fallbacks.

Overview context is allowed only through phrase-aware governed rules. Each
selected component records the rule, matched local phrase, and whether the
rendered phrase is equivalent to or narrower than its evidence. Unknown labels
without a safe grammatical copy role are rejected from the sentence and
reported for review rather than interpolated as raw prose.
