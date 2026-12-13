# Regional availability reconciliation — Milestone 2D

## Scope and deployment boundary

Both local databases have managed versions 016 and **017** (verified December
13, 2026). Do not re-baseline or reapply either migration. Development has
200 titles, 104 platforms, 2,515 offers and one verified availability scope.
The approved Breaking Bad collection (7, TV 1396, IN) at
`2026-12-13T05:24:07.715408+00:00` updated Netflix offer 177 (provider 8,
platform 1) from priority 0 to 1 and stored its regional attribution link.
Repeating the preview returned one unchanged offer and no mutations. The six US
rows exactly match the pre-apply verification copy. No US state was created.
The three series collection states remain intact. Reconciliation is manual and
requires 017 with a matching managed-history checksum. Collection and application
are separate operator decisions.

Development inspection on November 9, 2026 verified 200 titles (109 movies,
91 series), 2,515 availability rows (714 IN, 1,801 US; all TMDb), and history
versions 0/016. The completed 2C refresh has exactly three healthy series states:

| Content | TMDb ID | Verified source collection (UTC, November 8) | Videos / primary YouTube ID |
|---|---:|---|---|
| 15, The Last of Us | 100088 | 08:27:12.252432 | 4 / `uLtkt8BonwM` |
| 19, The Witcher | 71912 | 08:27:10.264079 | 6 / `ndl1W4ltcmg` |
| 84, House of the Dragon | 94997 | 08:27:10.256283 | 8 / `DotnJ7tTA34` |

All three retain zero failures, successful status and their original collection
times. House of the Dragon's last-air, last-episode and core latest-activity
dates are August 9; its obsolete next-episode date is NULL. Comparison with the
restore-verified pre-refresh backup found changes only in `content` (84),
`content_series_metadata` (84), and the three series/video state scopes.
Other table fingerprints, unrelated rows, schema, sequences and history match.
Planner and readiness audit agree that these titles are not due. The newly
generated plan selects **105 True Detective, 111 Black Mirror, 112 Severance**.
This milestone does not execute that plan.

## Existing architecture and root cause

The historical `fetch_tmdb_availability_certification.py` reads configured
targets and fetches watch providers plus movie release certifications or TV
content ratings. Its normalizer extracts IN/US `flatrate`, `rent`, `buy`, `free`
and `ads`, mapping `flatrate` to `streaming`. It skips malformed groups, ignores
regional links and has no authoritative completeness envelope. Old cache files
without collection sidecars do not establish provider freshness.

`import_availability_certification_from_preview.py` resolves external IDs with
a title/type fallback, maps platforms by case-insensitive name, inserts new
offer keys and skips existing ones. The unique key is
`(content_id,platform_id,availability_type,region_code,source_name)`. It does not
update priority/provider ID, remove disappeared offers, or distinguish missing
regions from empty snapshots. `fetched_at` defaults to import time.

The legacy importer remains available for its original additive/certification
use; **do not use it for availability refresh or destructive reconciliation**.
Its old previews are deliberately incompatible with the new verified contract.
The new workflow preserves fetch → saved snapshot → preview → reviewed apply,
reuses the existing TMDb HTTP/cache/retry implementation and monetization map,
and leaves certification and other ingestion behavior unchanged.

`content_availability` is the regional source of truth. `content_platforms`
contains older regionless compatibility relationships. Backend details formerly
selected IN, then US, then legacy offers; discovery defaulted to IN. Frontend
platform links discarded the displayed region and filters discarded it again.

## Source validation and deletion rules

`availability_snapshot.py` checks HTTP 200 and rejects duplicate keys before
the response is cached. It validates the saved response and its sidecar:
HTTP 200, canonical numeric ID, movie/TV request path, empty request parameters,
recomputed request signature, body SHA-256 and a timezone-aware, nonfuture source
collection time. No filesystem mtime or import timestamp can substitute for it.
The v2 envelope embeds the exact cached JSON text, so later cache replacement
does not change an approved snapshot. It uses a separate cache filename because
older caches and v1 receipts cannot establish that the response was checked
before parsing. Collect a new snapshot if you only have an older artifact.
This proves consistency of trusted local
collection artifacts, not cryptographic authentication of the upstream provider.

Supported reconciled territories remain **IN and US**. New territories need an
explicit reviewed allowlist change. Every offer must have a usable provider ID,
name, known monetization category and valid priority. Attribution links must be
HTTPS TMDb links for the same title, namespace and territory. Duplicate JSON keys,
duplicate provider/category pairs, unknown groups and malformed entries fail closed.

| Input | Operator outcome | Offers / verified source state |
|---|---|---|
| Valid complete regional offers | success | Converge exactly within that scope |
| All five categories explicitly empty, matching regional link | empty | Remove previous offers in that exact scope; record verified empty |
| Country absent from `results` | rejected `missing_region` | Preserve everything; absence is not confirmed empty |
| Link-only country or incomplete empty lists | rejected incomplete | Preserve everything |
| Malformed/partial response, rejected provider or unknown provenance | rejected | Preserve everything, including existing success/failure state |
| Older than last verified collection | rejected/skipped with explicit error | Preserve newer offers and state |
| Cached success at or before a newer failed attempt | rejected/skipped, except an identical offer-set no-op | Preserve latest failure and retry state |
| Same collection time with different snapshot body/provenance | rejected conflict | Preserve everything |
| Provider failure receipt | failed, after separate reviewed apply | Preserve offers, successful time, last change and previous snapshot evidence |
| Missing credentials/cache or incompatible offline cache | blocked locally | No provider-failure receipt or database state change |

The published endpoint describes a regional offer set but does **not explicitly
guarantee that omitted countries mean authoritative empty results**. We therefore
do not infer destructive emptiness from omission. A nonempty, structurally valid
regional object follows the endpoint's full offer-set semantics: omitted known
categories mean no offers in that category. Undetectable upstream semantic
omissions remain a provider risk; the operator sees every proposed removal.
Real provider responses may never supply all five explicit empty arrays. In that
case automated empty deletion remains blocked until independently authoritative
evidence and a reviewed contract change are available. Do not hand-edit receipts
to manufacture completeness.

## Identity, transactions and review preconditions

`availability_reconciliation.py` matches only canonical `external_ids.tmdb`
and the supplied internal ID/type. It has no title-name fallback. Platform
resolution first uses provider-ID mappings already present across TMDb offers,
then an unambiguous OTT platform name. Established names/IDs are not rewritten.
Ambiguous mappings or two provider IDs collapsing onto one platform reject the
whole regional operation before writes. A genuinely new provider creates one
platform, shared by that provider's distinct streaming/rent/buy/free/ads offers.

Existing data has provider ID **614 mapped to two platform IDs**, and platform IDs
**65 and 68 each associated with two provider IDs**. Only the reviewed Prime
territorial pairs on 68 can share that platform. The current
offer-derived mapping does not retain historical aliases once every corresponding
offer disappears; review provider renames/identity conflicts rather than guessing.
A dedicated platform identity registry is deferred until that need is demonstrated.

| Stored platform | Stored provider IDs | Current rows |
|---|---|---|
| 65, JioHotstar | 2336 / 614 | 70 / 2 |
| 80, VI movies and tv | 614 | 30 |
| 68, Amazon Prime Video | 119 / 9 | 40 / 19 |

### Provider identity review — December 13, 2026

Four successful TMDb responses supersede the earlier transport failures.
Both v2 IN movie receipts list VI movies and tv (614) and JioHotstar (2336)
together under streaming. The IN movie directory independently confirms both
names. The historical June 23 preview at `779971b` recorded 614 as VI for both
films. The issue is the duplicate assignment of 614 to JioHotstar, even though
there is now a genuine JioHotstar offer for each movie. No current absence is
used as evidence of a historical identity error.

| GET under /3 | UTC on December 13 | Verified identities |
|---|---|---|
| /movie/447365/watch/providers | 06:35:12.285955 | IN 614, 2336 streaming, 192 rent and buy |
| /movie/1022789/watch/providers | 06:35:13.821947 | IN 614, 2336 streaming, 192 rent and buy |
| /watch/providers/movie?watch_region=IN | 06:35:15.442882 | 119 Amazon Prime Video, 614 VI movies and tv, 2336 JioHotstar |
| /watch/providers/movie?watch_region=US | 06:35:17.080355 | 9 Amazon Prime Video |

Only TMDb IN/119 and US/9 may share one unambiguous Amazon Prime Video OTT
platform. Each offer retains its own provider ID. An unexpected pair, missing
canonical platform, conflicting name or ID assigned elsewhere blocks the scope.
Amazon Video and the two ad-supported variants remain separate. Display aliases
do not establish ingestion identity. Disney+ Hotstar and JioCinema remain
independent legacy records.

The guard checks both incoming and existing TMDb mappings, including offers
omitted from an authoritative empty response. Failure receipts keep their
independent failure-state behavior. Regenerate outstanding previews because
the review now binds regional identity evidence. Historical compatibility rose
from 262/379 to 304/379 nonempty scopes on unchanged data. The remaining 75 IN
scopes passed only after a rollback-only repair rehearsal. These counts measure
identity compatibility, not real-time availability.

### One-time historical duplicate repair — separate approval required

| Content | Remove on 65 | Preserve on 80 | Provider | Region/type |
|---|---:|---:|---|---|
| 167 Guardians of the Galaxy Vol. 3 | 2081 | 1524 | 614 | IN streaming |
| 183 Inside Out 2 | 2082 | 1803 | 614 | IN streaming |

The [repair command](../analytics/scripts/refresh/repair_availability_614.py)
pins both original movie receipt files, the Indian directory and its sidecar by
SHA-256. Use the private review package's unmodified `evidence` directory.
The four-row canonical digest is
`1916bbd03b2ec2536dd6c36e10fe83e0b192bc1907a4a0aa6ec28b91f0a677f2`.
The [test helper](../backend/tests/availability_repair_rehearsal.py) rejects
development. Neither command contacts TMDb.

Run from the repository root. Preview uses a read-only transaction. Check every
field, the source evidence and counts. If anything has drifted, stop for review.

```bash
EVIDENCE_DIR="$HOME/Library/Application Support/InsightStream/provider-review/20261213T063510Z/evidence"
python3 -m analytics.scripts.refresh.repair_availability_614 preview \
  --database insightstream_db --evidence-dir "$EVIDENCE_DIR"
```

Only after separate approval of that exact digest and the two deletions,
stop competing writers, create a new restore-verified backup and use the
printed private manifest. Replace both placeholders manually.

```bash
python3 backend/scripts/local_database.py backup
BACKUP_MANIFEST="<exact-new-manifest-path>"
APPROVED_SHA256="<separately-approved-preview-digest>"
python3 -m analytics.scripts.refresh.repair_availability_614 apply \
  --database insightstream_db --confirm-database insightstream_db \
  --evidence-dir "$EVIDENCE_DIR" --backup-manifest "$BACKUP_MANIFEST" \
  --approval-sha256 "$APPROVED_SHA256"
python3 backend/scripts/local_database.py fingerprint
```

Apply requires a matching restore-verified development backup under 24 hours old.
Provider and title advisory locks, table locks and row locks protect the checks.
The command compares exact movie, external ID, platform, suspect and counterpart
records and rejects unexpected IN collection state or extra duplicates. It
recomputes the approved digest under lock, verifies the two returned IDs and
compares the resulting offers, platforms and availability states against the
projected fingerprint before commit. Drift or an exception rolls back the
transaction. Repeat execution is refused. Afterward check 2,515 → 2,513 offers,
104 platforms, unchanged collection states, unrelated tables, sequences and
history against the backup. For recovery, restore to a new verification target
and separately review recovery of only the two original rows. Never overwrite
development.

The repair does not create verified listings. Until a separate reconciliation,
the two titles will lack JioHotstar locally. The December 13 receipts would add
2336, update VI and two YouTube offers, and remove two Google Play Movies offers
per film. Review these changes separately with fresh regional evidence. Never
reassign 614 to 2336 or merge platforms 65 and 80.

The transaction boundary is **one title / TMDb / region**. Apply takes a shared
provider-mapping advisory lock, a title advisory lock and relevant row locks,
recomputes the change set, validates the review fingerprint, writes all changes
and state, and verifies convergence before committing. Errors roll back that
scope. Independent scopes committed earlier in a manually operated batch remain
committed; reapplying an identical successful snapshot is a write-free no-op.
PostgreSQL sequence increments from a failed insertion are nontransactional;
ID gaps are harmless and are not missing offers.

The review binds the database, snapshot digest, current scoped rows, state and
candidate platform mappings. Applying requires its exact SHA-256 plus the exact
target name. A changed database, changed snapshot, modified review, new platform
binding or state change requires a new preview/review. Failed receipts with the
same attempt time are not counted twice. Unknown/remote targets and development
targets in a test process are rejected before a mutating connection is used.
All writers must use the reconciler during approved refresh operations; an
uncoordinated administrative writer can invalidate operational assumptions.

## Migration 017 and freshness

017 adds nullable `content_availability.source_url` and one
`content_availability_fetch_state` row per `(content_id,source_name,region_code)`.
It adds no columns to 016, does not replay historical migrations, and backfills
no historical success timestamp. It uses the existing managed migration ledger,
transaction handling and DDL allowlist.

| Field | Meaning |
|---|---|
| `last_attempted_at` | Collection receipt's source attempt time; failures do not pretend to be successes |
| `last_successful_at` | Actual verified HTTP collection time, including successful empty |
| `last_applied_at` | Database application transaction time |
| `last_changed_at` | Last actual offer insertion/update/removal time |
| `last_snapshot_sha256`, `last_request_signature` | Exact accepted snapshot and source request identity |
| `successful_empty`, `source_url` | Last good regional result and attribution link, retained through failure |
| `last_status`, `retryable`, `failure_class`, `consecutive_failure_count` | Latest applied outcome and bounded retry state |

Identical offer rows keep their IDs and timestamps. A later identical collection
advances collection state, not each offer. Inserted/changed offers receive the
source collection time in `fetched_at`; UTC session handling avoids implicit local
timezone conversion. Existing historical values remain unverified. Malformed
responses are reported without poisoning last-good database state; their rejected
attempts are not persisted as collection-state failures.

Assessment selects never-verified regions, then stale regions. Upcoming titles
within 90 days and releases within the past 30 days have a one-day cadence;
older titles have seven days, including successful empty results. Provider
retries use bounded exponential waits (2, 4 hours, then manual review after
three applied failures); permanent errors require review immediately. `--force`
changes assessment selection only. Collection remains explicitly bounded to one
title/region; there is no automatic fetch/apply loop or queue.

## API and frontend regional behavior

`GET /content/{id}/details?region=US` returns only US offers. An explicit empty
IN request never silently shows US or regionless legacy offers. Omitting region
retains historical IN→US fallback behavior, with requested/displayed region and
fallback exposed in the new optional `availability` response object. A verified
empty scope suppresses compatibility fallback in details, discovery, platform
results and homepage platform buckets/maps, including after a subsequent failed
provider request. Other sources' actual regional offers remain intact.

The new API fields work on 016 without referencing missing 017 objects; those
responses have unknown verification. After 017, source links and the last verified
TMDb snapshot time are exposed. The frontend identifies historical/unverified
listings and fallback geography; it never labels a collection as live availability.
Discovery persists country in URL filters, pagination and detail links; platform
links preserve the displayed country and all five offer categories. Clear filters
preserves country. Region state is URL-based, not stored as a user preference.
Platform metadata remains the global OTT list; regional queries determine offers.

The compact detail card places the country beside its heading, followed by one
muted freshness line and flat Streaming/Rent/Buy/Free/Ads rows. Chips open
InsightStream discovery filters, not provider playback. Last-good source dates
remain visible after a failed/incomplete check; verified-empty and unknown scopes
have distinct messages. Dates use UTC. The detail page's Access fact (including
the older Insight Summary fallback) uses these same regional offers and freshness
context, so historical data is labelled Historical rather than implying a live
streaming claim. Other sources' regional offers remain visible even when TMDb's
last successful collection was empty. Cast & Crew omits the redundant subtitle.
Run `npm run test:availability`, `npm run typecheck` and `npm run build` from
`frontend/`; the availability command covers 15 navigation/display-state cases.

Discovery/home also retain the existing regionless legacy compatibility fallback
where no regional rows or verified regional state exists. Those legacy matches
are not proof of availability in the selected country. The detail card shows
the displayed region and verification state. Removing the list compatibility
behavior and adding per-card provenance requires a separately reviewed
list-response contract change. Explicit detail
country requests never use that fallback, and verified empty regions suppress it.

Availability panels attribute JustWatch via TMDb and use the provided regional
TMDb link when verified. The official [watch-provider contract](https://developer.themoviedb.org/reference/tv-series-watch-providers)
requires JustWatch attribution and explains that its links are not provider deep
links. The [TMDb FAQ](https://developer.themoviedb.org/docs/faq) distinguishes
noncommercial access from commercial licensing and requires approved TMDb logo
and attribution treatment. Existing footer text alone is not evidence that all
branding obligations or commercial permissions have been satisfied. Public or
commercial release still requires that separate review; this milestone grants
no redistribution license and obtains no proprietary dataset.

## Operator commands

Run from the repository root. Target resolution reuses the existing private local
database configuration. Never pass a credential-bearing connection URL on the CLI.
`TMDB_READ_ACCESS_TOKEN` must already be present in the process environment for
network collection; no command below prints it.

### Read-only assessment — no HTTP, no PostgreSQL writes

```bash
python3 backend/scripts/local_database.py migrations status --target insightstream_db
python3 backend/scripts/local_database.py migrations validate --target insightstream_db
python3 -m analytics.scripts.refresh.refresh_availability assess --database insightstream_db --region IN --limit 3
python3 -m analytics.scripts.refresh.refresh_availability assess --database insightstream_db --region IN --content-id 7
```

Before 017, assessment reports historical counts and never-verified regional
freshness; preview/apply refuse to proceed. It does not regenerate the 2C plan.

### Tests

Routine `python3 backend/scripts/run_tests.py -q -rs` resets disposable test data.
Use fresh fixtures to leave both existing databases untouched. For focused checks
append `backend/tests/test_availability_reconciliation.py backend/tests/test_availability_provider_repair.py`
to the sandbox runner below. Prepare a new configuration for every run.

```bash
python3 backend/scripts/local_database.py migrations prepare-tests
MIGRATION_CHECKS="$HOME/Library/Application Support/InsightStream/migration-checks/<printed-run>.json"
python3 backend/scripts/run_tests.py --migration-env "$MIGRATION_CHECKS" --migration-fixtures -q -rs
```

For separately gated lifecycle tests, see [backend testing](backend_testing.md#migration-management-checks).
An already upgraded schema clone does not meet the pre-017 lifecycle prerequisite.
For another installation, follow [managed migrations](backend_database_setup.md#migration-management-baseline-and-history).
Never replay historical SQL or reset an existing database for a lifecycle test.

### Bounded collection, review and apply

Choose a unique artifact prefix for each title/region/collection. These commands
are examples for **separate operational approval**:

```bash
AVAILABILITY_RUN="analytics/processed/tmdb/availability/7-IN-$(date -u +%Y%m%dT%H%M%SZ)"

# NETWORK + local cache/snapshot FILE WRITES; zero PostgreSQL writes.
python3 -m analytics.scripts.refresh.refresh_availability fetch --database insightstream_db \
  --content-id 7 --region IN --network --snapshot "$AVAILABILITY_RUN.snapshot.json"

# Alternative: verified cached replay, no HTTP; preserves original source time.
# Use a DIFFERENT output path; never overwrite an approved snapshot/review.
python3 -m analytics.scripts.refresh.refresh_availability fetch --database insightstream_db \
  --content-id 7 --region IN --offline --snapshot "$AVAILABILITY_RUN.replay.json"

# Read-only DATABASE preview; writes only a local review FILE.
python3 -m analytics.scripts.refresh.refresh_availability preview --database insightstream_db \
  --snapshot "$AVAILABILITY_RUN.snapshot.json" --review "$AVAILABILITY_RUN.review.json"
```

Read every added/updated/removed offer and verify identity, region, collection time,
platform mapping and source evidence. Save the printed `approval_sha256` exactly.
A provider failure receipt must be reviewed as a failure-state-only operation,
not as an empty-offer apply. Invalid responses produce a nonzero rejection and no
review authorizing deletion. Preview always uses a PostgreSQL read-only transaction.

For an approved synthetic test apply, target a newly initialized fixture sandbox
from `--migration-fixtures` (the printed `fresh` database name), create a synthetic
snapshot for one of its fixture identities, and run preview/apply against that name.
Never use a development snapshot as an implicit fixture dependency. Use the same
commands below with `--database` and confirmation replaced by that exact sandbox.
The automated tests exercise this approved-review contract with persisted state.
To run that synthetic approved-apply case alone, prepare a new configuration
and use its exact printed path (not a configuration already used for fixtures):

```bash
python3 backend/scripts/local_database.py migrations prepare-tests
MIGRATION_CHECKS="$HOME/Library/Application Support/InsightStream/migration-checks/<new-printed-run>.json"
python3 backend/scripts/run_tests.py --migration-env "$MIGRATION_CHECKS" --migration-fixtures \
  backend/tests/test_availability_reconciliation.py::test_insertion_update_removal_and_idempotency_preserve_identical_rows -q
```

```bash
APPROVED_SHA256="<printed-and-reviewed-approval-sha256>"

# DEVELOPMENT DATA WRITE: only after approval; never fetches or changes schema.
python3 -m analytics.scripts.refresh.refresh_availability apply --database insightstream_db \
  --snapshot "$AVAILABILITY_RUN.snapshot.json" --review "$AVAILABILITY_RUN.review.json" \
  --approval-sha256 "$APPROVED_SHA256" --confirm-database insightstream_db

# Read-only post-apply assessment and exact convergence preview (new review path).
python3 -m analytics.scripts.refresh.refresh_availability assess --database insightstream_db --region IN --content-id 7
python3 -m analytics.scripts.refresh.refresh_availability preview --database insightstream_db \
  --snapshot "$AVAILABILITY_RUN.snapshot.json" --review "$AVAILABILITY_RUN.after.json"
python3 backend/scripts/local_database.py fingerprint
```

The second preview must have zero added/updated/removed offers and the expected
unchanged count. Source time must equal the reviewed collection time. Apply also
checks convergence inside the transaction. An interrupted operator batch can be
resumed per scope: successful identical snapshots are no-ops; stale reviews need
regeneration. No preview/applier silently calls TMDb.

## Follow-up decisions

1. Review the historical correction separately before widening reconciliation.
2. For each further approved bounded regional fetch/review/apply,
   retain before/after recovery evidence. Missing-country semantics remain a
   deliberate blocker for empty deletion, not an error to bypass.
3. Establish observed availability cadence and operator workload before adding
   more regions, automation or batches. Keep ratings-completion work separate.
4. Resume controlled catalog expansion only after mapping, freshness, source
   permissions and reconciliation evidence meet the catalog readiness criteria.
