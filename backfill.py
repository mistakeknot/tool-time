#!/usr/bin/env python3
"""Backfill events.jsonl from historical session transcripts.

Parses Claude Code, Codex CLI, and OpenClaw transcripts and appends unified
events to ~/.claude/tool-time/events.jsonl. Safe to re-run — deduplicates by
event ID against the live log and the archives. With --days, only events
newer than that window (at least MIN_WINDOW_DAYS) are considered, so the
archives that could hold their IDs are few.

This is the ONLY path that puts error-observable events (`event: "ToolUse"`)
into events.jsonl. Transcripts carry an explicit `is_error` flag per
tool_result; the PostToolUse hook never fires on failure and so can never
supply one. Without this running, every error count in stats.json is None.
"""

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # non-POSIX
    fcntl = None  # type: ignore[assignment]

from event_log import iter_event_lines
from parsers import (
    find_claude_code_sessions,
    find_codex_sessions,
    find_openclaw_sessions,
    parse_claude_code,
    parse_codex,
    parse_openclaw,
)

DATA_DIR = Path.home() / ".claude" / "tool-time"
EVENTS_FILE = DATA_DIR / "events.jsonl"
LOCK_FILE = DATA_DIR / ".rotate.lock"
LOCK_TIMEOUT_SECS = 30
# With --days, a transcript touched today can still be days old. Look back at
# least this far for events that were never recorded.
MIN_WINDOW_DAYS = 10


class RotationBusy(Exception):
    """maintain.py is rotating the log, or another backfill is running."""


def acquire_rotate_lock(timeout: float | None = None) -> int | None:
    """Take maintain.py's rotation lock for the duration of our appends.

    The duplicate check reads the live log and the archives once, up front. It
    stays valid only while no other backfill appends and no rotation moves
    files. rotate_events takes this same lock LOCK_EX|LOCK_NB and skips
    silently when it cannot get it, so holding it costs at most one deferred
    rotation. hook.sh appends without it, which is safe: its ids never collide
    with ours.

    Returns the fd to close (releasing the lock), or None if locking is
    unavailable on this platform. Raises RotationBusy on timeout: backfill
    is idempotent and re-runs within hours, so not writing is better than
    risking duplicates.
    """
    # Read the module constants at call time, not as parameter defaults:
    # a default binds at def time, so overriding LOCK_TIMEOUT_SECS (in a
    # test, or at runtime) would silently have no effect.
    if timeout is None:
        timeout = LOCK_TIMEOUT_SECS
    if fcntl is None:
        return None
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_FILE, os.O_CREAT | os.O_WRONLY, 0o644)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            if time.monotonic() >= deadline:
                os.close(fd)
                raise RotationBusy(
                    f"could not acquire {LOCK_FILE} within {timeout}s"
                )
            time.sleep(0.25)


def _parse_event_ts(ts_raw: object) -> datetime | None:
    """Parse an event timestamp (ISO string or numeric ms) to aware UTC."""
    try:
        if isinstance(ts_raw, (int, float)):
            return datetime.fromtimestamp(ts_raw / 1000, tz=timezone.utc)
        if isinstance(ts_raw, str) and ts_raw:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts
    except (ValueError, OSError, OverflowError):
        pass
    return None


def _unreadable(path: Path, exc: Exception) -> None:
    raise RuntimeError(f"cannot read {path.name}: {exc}")


def load_existing_ids(since: datetime | None = None) -> set[str]:
    """IDs of recorded ToolUse events, live and archived, from `since` on.

    Only ids this module could have written are worth holding: hook ids live
    in a different namespace (`<uuid>-<int>` vs this module's `<uuid>-t<int>`)
    and can never collide, so keeping them would just inflate the set. Raises
    if a file cannot be read: a partial set would let duplicates in.
    """
    ids: set[str] = set()
    for line in iter_event_lines(EVENTS_FILE, since=since, on_error=_unreadable):
        if b'"ToolUse"' not in line and b"\\u" not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("event") != "ToolUse":
            continue
        eid = event.get("id")
        if isinstance(eid, str):
            ids.add(eid)
    return ids


def recent(paths: list[Path], days: int | None) -> list[Path]:
    """Filter transcripts to those modified within the window."""
    if not days:
        return paths
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    kept = []
    for p in paths:
        try:
            if p.stat().st_mtime >= cutoff:
                kept.append(p)
        except OSError:
            continue
    return kept


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--days", type=int, default=None,
        help="Only parse transcripts modified in the last N days "
             "(default: all history).",
    )
    ap.add_argument("--quiet", action="store_true", help="Suppress the report.")
    args = ap.parse_args()

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    sources = [
        ("claude-code", recent(find_claude_code_sessions(), args.days), parse_claude_code),
        ("codex", recent(find_codex_sessions(), args.days), parse_codex),
        ("openclaw", recent(find_openclaw_sessions(), args.days), parse_openclaw),
    ]

    def say(*a):
        if not args.quiet:
            print(*a)

    for name, paths, _ in sources:
        say(f"Found {len(paths)} {name} sessions")

    new_events = 0
    skipped = 0
    too_old = 0
    failures = 0
    tools: Counter[str] = Counter()
    by_source: Counter[str] = Counter()
    with_error = 0

    # The lock must cover load_existing_ids() as well as the appends (see
    # acquire_rotate_lock). Parsing stays inside it so events stream to disk
    # instead of being held in memory.
    try:
        lock_fd = acquire_rotate_lock()
    except RotationBusy as e:
        print(f"backfill skipped: {e}", file=sys.stderr)
        return

    # An event at or after min_ts was recorded after min_ts too, so its id can
    # only be in the files load_existing_ids(min_ts) reads. Older or undated
    # events could be archived anywhere: only a full run looks for those.
    min_ts: datetime | None = None
    if args.days is not None:
        window = timedelta(days=max(args.days, MIN_WINDOW_DAYS))
        min_ts = datetime.now(timezone.utc) - window
    try:
        existing_ids = load_existing_ids(min_ts)
    except (OSError, RuntimeError) as e:
        print(f"backfill skipped: {e}", file=sys.stderr)
        if lock_fd is not None:
            os.close(lock_fd)
        return

    # O_APPEND + one write() per line. hooks/hook.sh appends to this same file
    # concurrently; a buffered multi-line flush can interleave with its writes
    # and tear a line. Each line here is well under PIPE_BUF, and O_APPEND
    # makes the offset update atomic, so writes cannot overlap.
    fd = os.open(EVENTS_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        for name, paths, parse in sources:
            for path in paths:
                try:
                    for event in parse(path):
                        if min_ts is not None:
                            ev_ts = _parse_event_ts(event.get("ts"))
                            if ev_ts is None or ev_ts < min_ts:
                                too_old += 1
                                continue
                        eid = str(event.get("id") or "")
                        if eid and eid in existing_ids:
                            skipped += 1
                            continue
                        existing_ids.add(eid)
                        os.write(fd, (json.dumps(event) + "\n").encode())
                        new_events += 1
                        tools[event.get("tool", "")] += 1
                        by_source[name] += 1
                        if event.get("error") is not None:
                            with_error += 1
                except Exception as e:  # one bad transcript must not stop the rest
                    failures += 1
                    print(f"  Error parsing {path.name}: {e}", file=sys.stderr)
    finally:
        os.close(fd)
        if lock_fd is not None:
            os.close(lock_fd)  # releases the flock

    say("\nBackfill complete:")
    say(f"  {new_events} new events written")
    say(f"  {skipped} duplicates skipped")
    if too_old:
        say(f"  {too_old} older than the --days window skipped (run without --days for those)")
    say(f"  {with_error} carried a tool error")
    if failures:
        say(f"  {failures} sessions failed to parse")
    if by_source:
        say("\nBy source:")
        for source, count in by_source.most_common():
            say(f"  {source}: {count}")
    if tools:
        say("\nTop 10 tools:")
        for tool, count in tools.most_common(10):
            say(f"  {tool}: {count}")


if __name__ == "__main__":
    main()
