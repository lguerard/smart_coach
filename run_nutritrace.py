#!/usr/bin/env python3
"""Cron entrypoint (every 5 minutes): today's NutriTrace diary read again.

NutriTrace sends a webhook when an item or water is added, but nothing
when one is edited or deleted: until the next read, Smart Coach kept the
item as it was first logged. Each account with an API token has today
read again (skipped when a page did it in the last 4 minutes). Silent
unless a read fails, so the log stays readable.
"""

import sys

import db
from ingest import nutritrace_api


def main() -> None:
    conn = db.connect()
    db.init_db(conn)
    for user in db.all_users(conn):
        outcome = nutritrace_api.sync_today_if_stale(
            conn, user["id"], max_age_sec=240, timeout=10)
        if outcome.startswith("failed"):
            print(f"{user['username']}: NutriTrace {outcome}")


if __name__ == "__main__" and sys.argv[1:] == ["--selfcheck"]:
    import tempfile
    from pathlib import Path

    conn = db.connect(Path(tempfile.mkdtemp()) / "run_nt.db")
    db.init_db(conn)
    db.create_user(conn, "a", "pw-123456")
    seen = []
    real = nutritrace_api.sync_today_if_stale
    nutritrace_api.sync_today_if_stale = (
        lambda c, uid, **kw: seen.append(kw["max_age_sec"]) or "off")
    db.connect = lambda *a, **k: conn
    main()
    nutritrace_api.sync_today_if_stale = real
    assert seen == [240], seen
    print("run_nutritrace.py: all checks passed (no live call made)")
elif __name__ == "__main__":
    main()
