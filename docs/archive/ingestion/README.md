# Archived Ingestion Docs

These documents are historical or superseded ingestion planning/runbook artifacts.

The current ingestion guide is:

```text
docs/data_ingestion_pipeline.md
```

Use that active guide for current metadata, ratings, availability, people/credits, series refresh, health-check, and TMDb keyword preview workflows.

For availability specifically, use the current
[regional snapshot procedure](../../availability_reconciliation.md). Old combined
availability/certification recipes here are additive and are not refresh
reconciliation instructions. Use [protected testing](../../backend_testing.md)
instead of archived bare-pytest or development-data fixture commands.

Archived docs are kept for traceability, old implementation context, and decision history. They should not be treated as current operational instructions when they conflict with `docs/data_ingestion_pipeline.md`.

Archived ingestion docs:

- `availability_and_certification_ingestion_plan.md`
- `basic_metadata_reconciliation_report.md`
- `credits_preview_notes.md`
- `data_ingestion_and_scoring_roadmap.md`
- `external_ids_and_metadata_provenance_plan.md`
- `external_ids_schema_update_plan.md`
- `full_ingestion_pipeline_guide.md`
- `metadata_ingestion_runbook.md`
- `people_credits_import_notes.md`
- `person_details_import_notes.md`
- `poster_backdrop_update_plan.md`
- `scalable_metadata_ingestion_plan.md`
- `tmdb_field_mapping_plan.md`
- `tmdb_metadata_gap_analysis.md`
