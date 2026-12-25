#!/usr/bin/env python3
"""Streaming reader over tool-time event logs (gzip archives + active events.jsonl).

Shares the ACTIVE_DAYS retention window constant with maintain.py and
backfill.py, plus a fast-path UTC timestamp check so readers and rotation can
skip older lines without full JSON parsing.
"""

import gzip
import re
import zlib
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path

# Days kept in the active events.jsonl file (summarize.py needs 7 days).
ACTIVE_DAYS = 10

_ARCHIVE_GLOB = "events-archive-*.jsonl.gz"
_ARCHIVE_NAME_RE = re.compile(
    r"^events-archive-(\d{8}T\d{6}Z)(?:-(\d+))?\.jsonl\.gz$"
)
# Raw `"ts":` cannot appear inside a JSON string because inner quotes are
# escaped. Match standard UTC ISO-8601 values only; anything unusual returns
# None so the caller falls back to full JSON parsing.
_FAST_TS_RE = re.compile(
    rb'(?:[{,\s])"ts"\s*:\s*"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|\+00:00)"'
)


def fast_utc_ts_prefix(raw_line: bytes) -> bytes | None:
    """Return the YYYY-MM-DDTHH:MM:SS UTC prefix from a raw JSONL line when
    unambiguous, or None to fall back to full JSON parsing."""
    if raw_line.count(b'"ts"') != 1:
        return None
    m = _FAST_TS_RE.search(raw_line)
    return m.group(1) if m else None


def is_before_cutoff_fast(raw_line: bytes, cutoff_sec: bytes) -> bool:
    """True when fast-path extraction proves the line's timestamp is strictly
    before cutoff_sec (UTC YYYY-MM-DDTHH:MM:SS). Returns False whenever
    uncertain so the caller falls back to full parsing."""
    ts_prefix = fast_utc_ts_prefix(raw_line)
    return ts_prefix is not None and ts_prefix < cutoff_sec


def _archive_sort_key(path: Path) -> tuple[str, int, str]:
    m = _ARCHIVE_NAME_RE.match(path.name)
    if m:
        stamp = m.group(1)
        seq = int(m.group(2)) if m.group(2) else 0
        return (stamp, seq, path.name)
    return ("", 0, path.name)


def archive_files(data_dir: Path) -> list[Path]:
    """Return completed gzip archives in chronological order.

    Pending archives (*.pending) and temp files (*.tmp) are ignored.
    """
    if not data_dir.is_dir():
        return []
    return sorted(data_dir.glob(_ARCHIVE_GLOB), key=_archive_sort_key)


def iter_event_lines(
    data_dir: Path,
    *,
    since: datetime | None = None,
    include_archives: bool = True,
    events_file: Path | None = None,
    on_error: Callable[[Path, Exception], None] | None = None,
) -> Iterator[str]:
    """Stream text lines from completed archives (oldest first) and then
    events.jsonl.

    Tolerant of unreadable, corrupt, or truncated archives: skips the bad
    archive (optionally notifying on_error) and continues with the rest.
    When `since` is given, lines whose fast-path UTC timestamp is strictly
    before `since` are skipped without decoding or JSON parsing; unusual
    lines are yielded so the caller can parse them accurately.
    """
    cutoff_sec: bytes | None = None
    if since is not None:
        since_utc = (
            since.replace(tzinfo=timezone.utc)
            if since.tzinfo is None
            else since.astimezone(timezone.utc)
        )
        cutoff_sec = since_utc.strftime("%Y-%m-%dT%H:%M:%S").encode("ascii")

    if include_archives:
        for archive in archive_files(data_dir):
            try:
                with gzip.open(archive, "rb") as f:
                    for raw_line in f:
                        if cutoff_sec is not None and is_before_cutoff_fast(
                            raw_line, cutoff_sec
                        ):
                            continue
                        yield raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            except (OSError, EOFError, zlib.error) as exc:
                if on_error is not None:
                    on_error(archive, exc)
                continue

    active = events_file if events_file is not None else (data_dir / "events.jsonl")
    if active.exists():
        try:
            with open(active, "rb") as f:
                for raw_line in f:
                    if cutoff_sec is not None and is_before_cutoff_fast(
                        raw_line, cutoff_sec
                    ):
                        continue
                    yield raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        except OSError as exc:
            if on_error is not None:
                on_error(active, exc)
