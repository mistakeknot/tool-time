#!/usr/bin/env python3
"""Tests for event_log.py — streaming reader across archives and active log."""

import gzip
import json
from datetime import datetime, timedelta, timezone

import event_log


def _ev_line(seq: int, days_ago: int) -> str:
    ts = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    return json.dumps({
        "v": 1, "id": f"s-{seq}", "ts": ts,
        "event": "PostToolUse", "tool": "Read", "project": "/p",
    })


def test_reads_archives_then_active_in_order(tmp_path):
    a1 = tmp_path / "events-archive-20260101T000000Z.jsonl.gz"
    a2 = tmp_path / "events-archive-20260101T000000Z-1.jsonl.gz"
    with gzip.open(a1, "wt") as f:
        f.write(_ev_line(1, 50) + "\n")
    with gzip.open(a2, "wt") as f:
        f.write(_ev_line(2, 30) + "\n")
    (tmp_path / "events.jsonl").write_text(_ev_line(3, 1) + "\n")

    ids = [json.loads(line)["id"] for line in event_log.iter_event_lines(tmp_path)]
    assert ids == ["s-1", "s-2", "s-3"]


def test_ignores_pending_archives(tmp_path):
    pending = tmp_path / "events-archive-20260101T000000Z.jsonl.gz.pending"
    with gzip.open(pending, "wt") as f:
        f.write(_ev_line(1, 50) + "\n")
    (tmp_path / "events.jsonl").write_text(_ev_line(2, 1) + "\n")

    ids = [json.loads(line)["id"] for line in event_log.iter_event_lines(tmp_path)]
    assert ids == ["s-2"]


def test_skips_corrupt_and_truncated_archives(tmp_path):
    bad = tmp_path / "events-archive-20260101T000000Z.jsonl.gz"
    bad.write_bytes(b"not a gzip stream at all")

    good_bytes = gzip.compress((_ev_line(10, 40) + "\n" + _ev_line(11, 39) + "\n").encode())
    trunc = tmp_path / "events-archive-20260102T000000Z.jsonl.gz"
    trunc.write_bytes(good_bytes[: len(good_bytes) // 2])

    ok = tmp_path / "events-archive-20260103T000000Z.jsonl.gz"
    with gzip.open(ok, "wt") as f:
        f.write(_ev_line(20, 20) + "\n")

    (tmp_path / "events.jsonl").write_text(_ev_line(30, 1) + "\n")

    ids = [json.loads(line)["id"] for line in event_log.iter_event_lines(tmp_path)]
    assert "s-20" in ids
    assert "s-30" in ids


def test_since_skips_older_lines_cheaply(tmp_path):
    old = _ev_line(1, 100)
    mid = _ev_line(2, 30)
    new = _ev_line(3, 1)
    with gzip.open(tmp_path / "events-archive-20260101T000000Z.jsonl.gz", "wt") as f:
        f.write(old + "\n" + mid + "\n")
    (tmp_path / "events.jsonl").write_text(new + "\n")

    since = datetime.now(timezone.utc) - timedelta(days=60)
    ids = [json.loads(line)["id"] for line in event_log.iter_event_lines(tmp_path, since=since)]
    assert ids == ["s-2", "s-3"]
