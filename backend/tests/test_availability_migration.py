"""017 lifecycle on new declarative and live-compatible schema-only sandboxes."""

import shutil
import json
import re

import pytest

from scripts import migration_management as manager
from scripts.database_snapshot import connect, snapshot, pg_command
from scripts.migration_database import create_sandbox


def clone_prepared_schema(source, destination, directory):
    """Copy the preauthorized live-compatible sandbox, never connect to dev.

    Preparation already verified the schema against development outside pytest.
    The test process keeps its development prohibition intact.
    """
    archive = directory / "schema.dump"
    pg_command(["pg_dump", "--schema-only", "--schema=public", "--schema=insightstream_migrations",
                "--format=custom", "--no-password", "--file=" + str(archive)], source["url"], directory)
    listing = pg_command(["pg_restore", "--list", str(archive)], destination["url"], directory).decode()
    toc = directory / "restore.list"
    toc.write_text("\n".join(line for line in listing.splitlines() if not re.search(r"\bSCHEMA - public\b", line)))
    pg_command(["pg_restore", "--no-owner", "--no-privileges", "--single-transaction", "--exit-on-error",
                "--no-password", "--use-list=" + str(toc), "--dbname=" + destination["database"], str(archive)],
               destination["url"], directory)
    original, copied = connect(source["url"]), connect(destination["url"])
    try:
        original.set_session(readonly=True)
        with original.cursor() as cursor:
            cursor.execute("SELECT version,kind,filename,checksum,applied_at,baseline_id,provenance,schema_sha256 FROM insightstream_migrations.history ORDER BY version")
            history = cursor.fetchall()
        with copied, copied.cursor() as cursor:
            for row in history:
                cursor.execute("INSERT INTO insightstream_migrations.history VALUES(%s,%s,%s,%s,%s,%s,%s::jsonb,%s)",
                               (*row[:6], json.dumps(row[6]), row[7]))
    finally:
        original.rollback()
        original.close()
        copied.close()


@pytest.mark.parametrize("profile", ["declarative", "live"])
def test_017_preserves_existing_records_rolls_back_and_tracks_history(migration_targets, tmp_path, monkeypatch, profile):
    # Each lifecycle owns new databases; never alter the routine test target.
    with monkeypatch.context() as configuration:
        # Pytest's DATABASE_URL points to fixtures. The provisioning helper reads
        # its administrative development URL only for CREATE-new/schema export.
        configuration.delenv("DATABASE_URL", raising=False)
        entry = create_sandbox()
    if profile == "live":
        clone_prepared_schema(migration_targets["existing"], entry, tmp_path)
    root = tmp_path / "repository"
    root.mkdir()
    for filename in ("schema.sql", "indexes.sql"):
        shutil.copyfile(manager.ROOT / filename, root / filename)
    shutil.copytree(manager.ROOT / "migrations", root / "migrations")
    real = root / "migrations/managed/017_availability_collection_state.sql"
    source = real.read_text()
    real.unlink()
    connection = connect(entry["url"])
    try:
        if profile == "declarative":
            manager.execute(connection, entry["database"], "initialize", entry["database"], root=root)
        assert manager.inspect(connection, entry["database"], root)["applied_versions"] == [16]
        with connection:
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO content(title,content_type) VALUES('Synthetic 017 sentinel','movie') RETURNING id")
                content_id = cursor.fetchone()[0]
                cursor.execute("INSERT INTO platforms(name,platform_type) VALUES('Synthetic 017 platform','ott') RETURNING id")
                platform_id = cursor.fetchone()[0]
                cursor.execute("""INSERT INTO content_availability(content_id,platform_id,availability_type,region_code,source_name,source_provider_id,fetched_at)
                    VALUES(%s,%s,'streaming','IN','tmdb','900001','2026-07-01')""", (content_id, platform_id))
        before = snapshot(connection)
        connection.rollback()
        real.write_text(source)
        broken = root / "migrations/managed/018_transaction_failure.sql"
        broken.write_text(manager.HEADER + "\nCREATE INDEX fail_017 ON public.content(nonexistent_column);\n")
        with pytest.raises(manager.MigrationError, match="rolled back"):
            manager.execute(connection, entry["database"], "apply", entry["database"], root=root)
        failed = snapshot(connection)
        connection.rollback()
        assert failed["tables"] == before["tables"]
        assert failed["schema_sha256"] == before["schema_sha256"]
        assert failed["migration_management"] == before["migration_management"]
        broken.unlink()
        assert manager.execute(connection, entry["database"], "apply", entry["database"], root=root)["executed_now"] == [17]
        assert manager.execute(connection, entry["database"], "apply", entry["database"], root=root)["executed_now"] == []
        after = snapshot(connection)
        assert after["sequences_sha256"] == before["sequences_sha256"]
        assert after["tables"]["content_availability_fetch_state"]["rows"] == 0
        with connection.cursor() as cursor:
            cursor.execute("SELECT content_id,platform_id,source_provider_id,fetched_at::date::text,source_url FROM content_availability")
            assert cursor.fetchall() == [(content_id, platform_id, '900001', '2026-07-01', None)]
            cursor.execute("SELECT version FROM insightstream_migrations.history ORDER BY version")
            assert cursor.fetchall() == [(0,), (16,), (17,)]
        for table, value in before["tables"].items():
            if table != "content_availability":
                assert after["tables"][table] == value
    finally:
        connection.rollback()
        connection.close()
