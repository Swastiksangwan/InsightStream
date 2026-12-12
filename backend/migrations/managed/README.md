New reviewed transactional migrations belong here with contiguous versions.
016 is `016_series_collection_state.sql`; 017 is reserved by
`017_availability_collection_state.sql` and is pending on the existing databases.
Inspect the directory/history before choosing the next new version, currently
**018**. Never reuse or edit an applied version. Historical SQL in the parent directory is
archived evidence and is never discovered as pending work.

Each file starts with `-- insightstream-migration: transactional`. See
[Database Setup and Recovery](../../../docs/backend_database_setup.md) for supported
SQL, baseline profiles, preview, disposable testing and approved application.
