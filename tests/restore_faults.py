"""Inject SQLITE_FULL at a specific journal write without filling the filesystem."""

from contextlib import contextmanager
from unittest.mock import patch

from immich_ctl.restore_apply import open_state


def full_at(operation, *, shared=False):
    @contextmanager
    def limited(*args):
        with open_state(*args) as db:
            # SQLite cannot shrink the cap below the current database size.
            # Force an overflow page on the target write. The transaction rolls back.
            db.execute("PRAGMA max_page_count=1")
            db.execute(f"""CREATE TEMP TRIGGER simulate_full BEFORE {operation}
                BEGIN INSERT INTO restore_ids VALUES ('fault','page',zeroblob(1048576)); END""")
            yield db

    module = "restore_shared_apply" if shared else "restore_apply"
    return patch(f"immich_ctl.{module}.open_state", limited)
