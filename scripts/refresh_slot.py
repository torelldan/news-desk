#!/usr/bin/env python3
"""Skip a scheduled refresh when this Chicago slot already has a commit.

Manual runs do not call this. The workflow step is limited to schedule events.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import desklib as d

SUBJECT = re.compile(r"Refresh desk \d{4}-\d{2}-\d{2}\Z")


def latest_refresh_commit() -> datetime | None:
    log = subprocess.check_output(["git", "log", "-80", "--pretty=format:%cI%x09%s"], text=True)
    for line in log.splitlines():
        if "\t" not in line:
            continue
        stamp, subject = line.split("\t", 1)
        if SUBJECT.fullmatch(subject.strip()):
            return datetime.fromisoformat(stamp)
    return None


def main() -> None:
    latest = latest_refresh_commit()
    now = datetime.now(d.CT)
    start = d.refresh_slot_start(now)
    if d.scheduled_refresh_due(now, latest):
        when = latest.isoformat() if latest else "none"
        print(f"Slot {start.strftime('%Y-%m-%d %H:%M %Z')} is due. Latest refresh: {when}.")
        return
    print(
        f"Slot {start.strftime('%Y-%m-%d %H:%M %Z')} already has a refresh "
        f"({latest.isoformat()}). Skipping this scheduled run."
    )
    env_path = os.environ.get("GITHUB_ENV")
    if env_path:
        with open(env_path, "a", encoding="utf-8") as handle:
            handle.write("SKIP_REFRESH=1\n")


if __name__ == "__main__":
    main()
