#!/usr/bin/env python3
"""Tests for event_log.py, the reader over the live log and its archives."""

import gzip
import json
from datetime import datetime, timedelta, timezone

import pytest

from event_log import iter_event_lines, parse_ts

NOW = datetime.now(timezone.utc)


def _line(seq: int, days_ago: float) -> str:
    ts = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return json.dumps({"id": seq, "ts": ts, "event": "PostToolUse", "tool": "Read"}) + "\n"


def _archive(tmp_path, days_ago: float, suffix: str = ""):
    stamp = (NOW - timedelta(days=days_ago)).strftime("%Y%m%dT%H%M%SZ")
    return tmp_path / f"events-archive-{stamp}{suffix}.jsonl"


def _ids(tmp_path, **kwargs) -> list[int]:
    lines = iter_event_lines(tmp_path / "events.jsonl", **kwargs)
    return [json.loads(line)["id"] for line in lines]


def _gz(plain, text: str) -> None:
    plain.with_name(plain.name + ".gz").write_bytes(gzip.compress(text.encode()))


def test_reads_all_segments_oldest_first_then_live(tmp_path):
    _gz(_archive(tmp_path, 50), _line(1, 51))
    _archive(tmp_path, 50, "-1").write_text(_line(2, 50))
    _gz(_archive(tmp_path, 50, "-10"), _line(3, 50))
    (tmp_path / "events.jsonl").write_text(_line(4, 1))
    assert _ids(tmp_path) == [1, 2, 3, 4]


def test_nothing_there(tmp_path):
    assert _ids(tmp_path) == []


def test_plain_segment_wins_over_its_gz(tmp_path):
    plain = _archive(tmp_path, 1)
    plain.write_text(_line(1, 2) + _line(2, 2))
    _gz(plain, _line(1, 2))
    assert _ids(tmp_path) == [1, 2]


def test_skips_unreadable_archives_and_says_so(tmp_path, capsys):
    bad = _archive(tmp_path, 40)
    bad.with_name(bad.name + ".gz").write_bytes(b"not gzip")
    cut = _archive(tmp_path, 30)
    cut.with_name(cut.name + ".gz").write_bytes(gzip.compress(_line(1, 31).encode())[:-12])
    (tmp_path / "events.jsonl").write_text(_line(2, 1))
    assert _ids(tmp_path)[-1] == 2
    err = capsys.readouterr().err
    assert bad.name in err and cut.name in err


def test_since_skips_old_segments_and_lines(tmp_path):
    old = _archive(tmp_path, 40)
    old.with_name(old.name + ".gz").write_bytes(b"not gzip: must not even be opened")
    _gz(_archive(tmp_path, 5), _line(1, 20) + _line(2, 6))
    (tmp_path / "events.jsonl").write_text(_line(3, 1))

    def fail(path, exc):
        raise AssertionError(path)

    assert _ids(tmp_path, since=NOW - timedelta(days=7), on_error=fail) == [2, 3]


def test_uncertain_timestamps_are_left_to_the_caller(tmp_path):
    old, new = "2020-01-01T00:00:00Z", NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    (tmp_path / "events.jsonl").write_text(
        f'{{"id":1,"t\\u0073":"{new}","x":{{"ts":"{old}"}}}}\n'
        f'{{"id":2,"ts":"{new}","x":{{"ts":"{old}"}}}}\n'
        '{"id":3,"ts":1700000000000}\n'
        '{"id":4,"ts":"2020-01-01T00:00:00+02:00"}\n'
        '{"id":5}\n'
        f'{{"id":6,"ts" : "{old}"}}\n'
    )
    assert _ids(tmp_path, since=NOW - timedelta(days=7)) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("moment", ["listing", "reading"])
def test_rotation_during_a_read_leaves_no_gap_or_repeat(tmp_path, monkeypatch, moment):
    import event_log

    events = tmp_path / "events.jsonl"
    _gz(_archive(tmp_path, 5), _line(1, 6))
    events.write_text(_line(2, 1))

    def rotate():
        events.rename(_archive(tmp_path, 0))
        events.write_text(_line(3, 0))

    if moment == "listing":
        real = event_log.archive_segments
        monkeypatch.setattr(
            event_log, "archive_segments", lambda d: (rotate(), real(d))[1]
        )
        assert _ids(tmp_path) == [1, 2]
    else:
        lines = iter_event_lines(events)
        got = [json.loads(next(lines))["id"]]
        rotate()
        got += [json.loads(line)["id"] for line in lines]
        assert got == [1, 2]


@pytest.mark.parametrize("raw", [
    None, "", "yesterday", True, False, [], {}, float("nan"), float("inf"), 1e30,
    "0001-01-01T00:00:00+05:00",
])
def test_parse_ts_rejects(raw):
    assert parse_ts(raw) is None
