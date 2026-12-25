#!/usr/bin/env python3
"""Streaming reader for the tool-time event log.

The log is events.jsonl (live, appended by hook.sh and backfill.py) plus the
segments maintain.py has rotated out: events-archive-<UTC stamp>.jsonl, later
compressed to .jsonl.gz. A plain segment is always complete, so it wins while
both forms exist. The stamp is the rotation time: nothing in a segment was
written after it.
"""

import gzip
import json
import os
import re
import sys
import zlib
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_ARCHIVE_RE = re.compile(r"^(events-archive-(\d{8}T\d{6}Z)(?:-(\d+))?\.jsonl)(?:\.gz)?$")
# Tolerance for a clock step between writing an event and rotating it.
_STAMP_MARGIN = timedelta(days=1)
_TEXT_FIELDS = ("id", "event", "tool", "project", "session", "source", "model", "skill", "file")
# UTC ISO-8601 only; anything else is left for the caller to parse.
_UTC_TS_RE = re.compile(
    rb'[{,\s]"ts"\s*:\s*"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|\+00:00)"'
)


def parse_ts(raw: object) -> datetime | None:
    """An event's `ts` as aware UTC, or None if missing or malformed.

    The one timestamp parser for every reader. Transcripts supply ISO strings,
    sometimes without an offset (read as UTC), or milliseconds.
    """
    try:
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
        if isinstance(raw, str):
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    except (ValueError, OSError, OverflowError):
        pass
    return None


def archive_stamp(path: Path) -> datetime | None:
    """Rotation time from an archive's name, or None if it is not one of ours."""
    m = _ARCHIVE_RE.match(path.name)
    if m is None:
        return None
    try:
        return datetime.strptime(m.group(2), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def archive_segments(data_dir: Path) -> list[Path]:
    """Every archived segment once, by its plain .jsonl path, oldest first."""
    found: dict[Path, tuple[datetime, int]] = {}
    for path in data_dir.glob("events-archive-*.jsonl*"):
        stamp = archive_stamp(path)
        if stamp is not None:
            m = _ARCHIVE_RE.match(path.name)
            found[data_dir / m.group(1)] = (stamp, int(m.group(3) or 0))
    return sorted(found, key=found.__getitem__)


def is_before(raw_line: bytes, cutoff_sec: bytes) -> bool:
    """True only when the line is certainly older than cutoff_sec (UTC,
    YYYY-MM-DDTHH:MM:SS). A raw `"ts"` cannot occur inside a JSON string (its
    quotes would be escaped); lines with \\u escapes or several "ts" keys are
    never judged here."""
    if raw_line.count(b'"ts"') != 1 or b"\\u" in raw_line:
        return False
    m = _UTC_TS_RE.search(raw_line)
    return m is not None and m.group(1) < cutoff_sec


def iter_event_lines(
    events_file: Path,
    since: datetime | None = None,
    on_error: Callable[[Path, Exception], None] | None = None,
) -> Iterator[bytes]:
    """Yield raw lines from the archives, oldest first, then the live file.

    `since` skips whole segments and single lines that are certainly older; the
    caller still checks the rest. Without on_error, an unreadable archive is
    reported on stderr and skipped, and an unreadable live file raises.
    """
    data_dir = events_file.parent
    cutoff = since.astimezone(timezone.utc) if since is not None else None
    cutoff_sec = cutoff.strftime("%Y-%m-%dT%H:%M:%S").encode() if cutoff else b""

    # Open the live file before listing segments: a rotation in between then
    # shows up as a segment with the same inode (skipped), not as a gap.
    live = None
    try:
        live = open(events_file, "rb")
    except FileNotFoundError:
        pass
    except OSError as exc:
        if on_error is None:
            raise
        on_error(events_file, exc)
    try:
        for plain in archive_segments(data_dir):
            if cutoff and archive_stamp(plain) < cutoff - _STAMP_MARGIN:
                continue
            path = plain
            try:
                try:
                    f = open(plain, "rb")
                except FileNotFoundError:
                    path = plain.with_name(plain.name + ".gz")
                    if path.stat().st_size == 0:  # gzip reads this as no lines
                        raise EOFError("empty archive")
                    f = gzip.open(path, "rb")
                with f:
                    if live and path is plain and os.path.sameopenfile(
                        f.fileno(), live.fileno()
                    ):
                        continue
                    for raw_line in f:
                        if not (cutoff_sec and is_before(raw_line, cutoff_sec)):
                            yield raw_line
            except (OSError, EOFError, zlib.error) as exc:
                if on_error is not None:
                    on_error(path, exc)
                else:
                    print(f"tool-time: skipped {path.name}: {exc}", file=sys.stderr)
        if live:
            try:
                for raw_line in live:
                    if not (cutoff_sec and is_before(raw_line, cutoff_sec)):
                        yield raw_line
            except OSError as exc:
                if on_error is None:
                    raise
                on_error(events_file, exc)
    finally:
        if live:
            live.close()


def iter_events(
    events_file: Path,
    since: datetime | None = None,
    on_error: Callable[[Path, Exception], None] | None = None,
    accept: Callable[[bytes], bool] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield decoded events for anything that counts them.

    Malformed lines are skipped, and a text field that is not text (an MCP
    tool may take a structured `skill` argument) is dropped from its event.
    `accept` can reject a raw line before the costly JSON parsing.

    Each transcript event is yielded once: before 0.4.5, backfill could record
    one again after it had been archived. Its id is unique. Hook ids are not,
    so equal ones are different calls and all are kept.
    """
    seen: set[str] = set()
    for raw_line in iter_event_lines(events_file, since=since, on_error=on_error):
        if accept is not None and not accept(raw_line):
            continue
        try:
            event = json.loads(raw_line)
        except ValueError:  # malformed JSON or UTF-8
            continue
        if not isinstance(event, dict):
            continue
        for field in _TEXT_FIELDS:
            if not isinstance(event.get(field, ""), str):
                del event[field]
        if event.get("event") == "ToolUse" and event.get("id"):
            if event["id"] in seen:
                continue
            seen.add(event["id"])
        yield event
