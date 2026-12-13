"""Rehearse the same historical correction inside an isolated test transaction."""

from analytics.scripts.refresh import repair_availability_614 as repair
from analytics.scripts.ingestion.availability_snapshot import SnapshotError, digest
from scripts.migration_database import SANDBOX_NAME, verify_target
from app.core.database_safety import TEST_DATABASE


def rehearse(conn, target):
    if (target != TEST_DATABASE and not SANDBOX_NAME.fullmatch(target)) or not conn.in_transaction():
        raise SnapshotError("An isolated test transaction is required")
    verify_target(conn.connection.driver_connection, target, write=True)
    repair._lock(conn)
    repair._delete_checked(conn)
    return digest(repair.EXPECTED)
