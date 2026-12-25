#!/usr/bin/env python3
"""Tests for transcript backfill: id namespacing, dedup, and source preference.

Every failure mode guarded here is silent. A colliding id drops events with
no error; a missing source preference doubles counts that still look
plausible; a lost `is_error` turns a measured failure into None. None of
these raise, so they have to be asserted directly.
"""

import json
import os
import subprocess
import sys

import pytest
from pathlib import Path

from parsers import parse_claude_code
from summarize import prefer_transcript_events, session_of

SESSION = "11111111-2222-3333-4444-555555555555"


def write_transcript(tmp_path: Path, calls: list[tuple[str, str, bool, str]]) -> Path:
    """Build a minimal Claude Code transcript.

    calls: (tool_name, file_path, is_error, result_text)
    """
    lines = []
    for i, (tool, path, is_error, result) in enumerate(calls):
        tuid = f"toolu_{i:04d}"
        lines.append({
            "type": "assistant",
            "sessionId": SESSION,
            "cwd": "/proj",
            "timestamp": "2026-08-07T00:00:00Z",
            "message": {
                "model": "claude-opus-5",
                "content": [{
                    "type": "tool_use", "id": tuid, "name": tool,
                    "input": {"file_path": path} if path else {},
                }],
            },
        })
        lines.append({
            "type": "user",
            "sessionId": SESSION,
            "timestamp": "2026-08-07T00:00:01Z",
            "message": {
                "content": [{
                    "type": "tool_result", "tool_use_id": tuid,
                    "is_error": is_error, "content": result,
                }],
            },
        })
    p = tmp_path / f"{SESSION}.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return p


# --- id namespacing ---

def test_parser_ids_never_collide_with_hook_ids(tmp_path):
    """The whole reason transcript events never landed.

    hooks/hook.sh emits `<session>-<int>` from a counter that ticks on five
    hook events; the parser's ticks only on tool calls. Same namespace, and
    dedup-by-id silently dropped every parser event for a session the hook
    had already touched.
    """
    t = write_transcript(tmp_path, [("Read", "/a.py", False, "ok")] * 5)
    parser_ids = {e["id"] for e in parse_claude_code(t)}
    hook_ids = {f"{SESSION}-{n}" for n in range(1, 100)}
    assert parser_ids.isdisjoint(hook_ids), (
        f"parser ids collide with hook ids: {parser_ids & hook_ids}"
    )


def test_parser_ids_are_stable_across_runs(tmp_path):
    """Dedup depends on the same call getting the same id every parse."""
    t = write_transcript(tmp_path, [("Read", "/a.py", False, "ok")] * 3)
    assert [e["id"] for e in parse_claude_code(t)] == [e["id"] for e in parse_claude_code(t)]


def test_parser_emits_explicit_session(tmp_path):
    t = write_transcript(tmp_path, [("Read", "/a.py", False, "ok")])
    events = list(parse_claude_code(t))
    assert all(e["session"] == SESSION for e in events)
    assert all(session_of(e) == SESSION for e in events)


def test_session_of_falls_back_for_hook_events():
    """Hook events have no `session` key and must still resolve."""
    assert session_of({"id": f"{SESSION}-42"}) == SESSION


# --- error truth ---

def test_tool_failure_survives_into_the_event(tmp_path):
    t = write_transcript(tmp_path, [
        ("Edit", "/a.py", True, "<tool_use_error>File has not been read yet.</tool_use_error>"),
        ("Edit", "/b.py", False, "ok"),
    ])
    events = {e["file"]: e for e in parse_claude_code(t)}
    assert "has not been read yet" in events["/a.py"]["error"]
    assert events["/b.py"]["error"] is None


def test_transcript_events_are_error_observable(tmp_path):
    """summarize.py counts errors only from `event == "ToolUse"`."""
    t = write_transcript(tmp_path, [("Edit", "/a.py", True, "boom")])
    assert all(e["event"] == "ToolUse" for e in parse_claude_code(t))


# --- source preference ---

def hook_ev(session, n, tool="Edit"):
    return {"id": f"{session}-{n}", "event": "PostToolUse", "tool": tool}


def tool_ev(session, n, tool="Edit", error=None):
    return {"id": f"{session}-t{n}", "session": session, "event": "ToolUse",
            "tool": tool, "error": error}


def test_hook_events_dropped_for_covered_session():
    """Both paths record the same call — keeping both doubles every count."""
    events = [hook_ev("s1", 1), hook_ev("s1", 2), tool_ev("s1", 1), tool_ev("s1", 2)]
    kept = prefer_transcript_events(events)
    assert len(kept) == 2
    assert all(e["event"] == "ToolUse" for e in kept)


def test_hook_events_kept_for_uncovered_session():
    """Preference is per session: backfill coverage is per session, so a
    global rule would erase sessions the transcript never reached."""
    events = [hook_ev("s1", 1), tool_ev("s1", 1), hook_ev("s2", 1), hook_ev("s2", 2)]
    kept = prefer_transcript_events(events)
    sessions = [session_of(e) for e in kept]
    assert sessions.count("s2") == 2, "uncovered session lost its only events"
    assert sessions.count("s1") == 1


def test_no_transcript_events_is_a_passthrough():
    events = [hook_ev("s1", 1), hook_ev("s1", 2)]
    assert prefer_transcript_events(events) == events


def test_preference_does_not_drop_non_tool_events():
    """UserPromptSubmit/Stop ride the same file and are not tool records."""
    other = {"id": "s1-9", "event": "Stop", "tool": ""}
    kept = prefer_transcript_events([other, tool_ev("s1", 1)])
    assert other in kept


# --- end to end ---

def test_backfill_is_idempotent(tmp_path, monkeypatch):
    """A second run must write nothing, or events.jsonl grows without bound."""
    import backfill

    events_file = tmp_path / "events.jsonl"
    monkeypatch.setattr(backfill, "EVENTS_FILE", events_file)
    monkeypatch.setattr(backfill, "DATA_DIR", tmp_path)
    monkeypatch.setattr(backfill, "LOCK_FILE", tmp_path / ".rotate.lock")
    t = write_transcript(tmp_path, [("Edit", "/a.py", True, "boom"),
                                    ("Read", "/a.py", False, "ok")])
    monkeypatch.setattr(backfill, "find_claude_code_sessions", lambda: [t])
    monkeypatch.setattr(backfill, "find_codex_sessions", lambda: [])
    monkeypatch.setattr(backfill, "find_openclaw_sessions", lambda: [])
    monkeypatch.setattr(sys, "argv", ["backfill.py", "--quiet"])

    backfill.main()
    first = events_file.read_text().splitlines()
    backfill.main()
    second = events_file.read_text().splitlines()

    assert len(first) == 2
    assert first == second, "re-running backfill duplicated events"


def test_load_existing_ids_ignores_hook_events(tmp_path, monkeypatch):
    """Holding hook ids would bloat the set with ids that cannot collide."""
    import backfill

    events_file = tmp_path / "events.jsonl"
    events_file.write_text(
        json.dumps({"id": "s1-1", "event": "PostToolUse"}) + "\n"
        + json.dumps({"id": "s1-t1", "event": "ToolUse"}) + "\n"
    )
    monkeypatch.setattr(backfill, "EVENTS_FILE", events_file)
    assert backfill.load_existing_ids() == {"s1-t1"}


def test_backfill_cli_runs():
    """The hook invokes this as a subprocess; an import error there is silent."""
    r = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "backfill.py"), "--help"],
        capture_output=True, text=True,
    )
    assert r.returncode == 0, r.stderr
    assert "--days" in r.stdout


# --- rotation race ---

def test_backfill_skips_while_rotation_holds_the_lock(tmp_path, monkeypatch):
    """maintain.py rewrites events.jsonl read-filter-replace. Appending into
    that window loses the lines, so backfill must decline, not race."""
    import fcntl

    import backfill

    monkeypatch.setattr(backfill, "DATA_DIR", tmp_path)
    monkeypatch.setattr(backfill, "EVENTS_FILE", tmp_path / "events.jsonl")
    monkeypatch.setattr(backfill, "LOCK_FILE", tmp_path / ".rotate.lock")
    monkeypatch.setattr(backfill, "LOCK_TIMEOUT_SECS", 0.5)

    t = write_transcript(tmp_path, [("Edit", "/a.py", True, "boom")])
    monkeypatch.setattr(backfill, "find_claude_code_sessions", lambda: [t])
    monkeypatch.setattr(backfill, "find_codex_sessions", lambda: [])
    monkeypatch.setattr(backfill, "find_openclaw_sessions", lambda: [])
    monkeypatch.setattr(sys, "argv", ["backfill.py", "--quiet"])

    held = os.open(tmp_path / ".rotate.lock", os.O_CREAT | os.O_WRONLY, 0o644)
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        backfill.main()  # must return without writing, not hang or raise
    finally:
        os.close(held)

    assert not (tmp_path / "events.jsonl").exists(), (
        "backfill wrote into a file being rotated"
    )


def test_backfill_writes_once_the_lock_is_free(tmp_path, monkeypatch):
    """The skip above must be a deferral, not a permanent refusal."""
    import backfill

    monkeypatch.setattr(backfill, "DATA_DIR", tmp_path)
    monkeypatch.setattr(backfill, "EVENTS_FILE", tmp_path / "events.jsonl")
    monkeypatch.setattr(backfill, "LOCK_FILE", tmp_path / ".rotate.lock")
    monkeypatch.setattr(backfill, "LOCK_TIMEOUT_SECS", 0.5)

    t = write_transcript(tmp_path, [("Edit", "/a.py", True, "boom")])
    monkeypatch.setattr(backfill, "find_claude_code_sessions", lambda: [t])
    monkeypatch.setattr(backfill, "find_codex_sessions", lambda: [])
    monkeypatch.setattr(backfill, "find_openclaw_sessions", lambda: [])
    monkeypatch.setattr(sys, "argv", ["backfill.py", "--quiet"])

    backfill.main()
    assert len((tmp_path / "events.jsonl").read_text().splitlines()) == 1


def test_lock_is_released_after_a_successful_run(tmp_path, monkeypatch):
    """A leaked flock would block every future rotation silently."""
    import fcntl

    import backfill

    monkeypatch.setattr(backfill, "DATA_DIR", tmp_path)
    monkeypatch.setattr(backfill, "EVENTS_FILE", tmp_path / "events.jsonl")
    monkeypatch.setattr(backfill, "LOCK_FILE", tmp_path / ".rotate.lock")
    t = write_transcript(tmp_path, [("Read", "/a.py", False, "ok")])
    monkeypatch.setattr(backfill, "find_claude_code_sessions", lambda: [t])
    monkeypatch.setattr(backfill, "find_codex_sessions", lambda: [])
    monkeypatch.setattr(backfill, "find_openclaw_sessions", lambda: [])
    monkeypatch.setattr(sys, "argv", ["backfill.py", "--quiet"])
    backfill.main()

    fd = os.open(tmp_path / ".rotate.lock", os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # must not raise
    finally:
        os.close(fd)


def test_rotation_defers_while_backfill_holds_the_lock(tmp_path, monkeypatch):
    """The invariant from the other side: maintain.py must not rewrite
    events.jsonl while backfill is appending to it. Both must agree on the
    same lock path, which is easy to break silently by moving either file.
    """
    import backfill
    import maintain

    monkeypatch.setattr(backfill, "DATA_DIR", tmp_path)
    monkeypatch.setattr(backfill, "LOCK_FILE", tmp_path / ".rotate.lock")
    monkeypatch.setattr(maintain, "ROTATE_SIZE_BYTES", 1024)

    events = tmp_path / "events.jsonl"
    old = json.dumps({"id": "s-1", "ts": "2020-01-01T00:00:00Z",
                      "event": "PostToolUse", "tool": "Bash"})
    events.write_text((old + "\n") * 200)
    before = events.read_text()
    assert events.stat().st_size > 1024, "fixture must exceed the rotate threshold"

    lock_fd = backfill.acquire_rotate_lock(timeout=1)
    assert lock_fd is not None, "flock unavailable — this test proves nothing"
    try:
        maintain.rotate_events(tmp_path)
    finally:
        os.close(lock_fd)

    assert events.read_text() == before, "rotation moved the file mid-backfill"
    assert not list(tmp_path.glob("events-segment-*"))

    # ...and once the lock is free, it does rotate — otherwise the assertion
    # above would pass for the wrong reason (e.g. nothing was old enough).
    maintain.rotate_events(tmp_path)
    assert list(tmp_path.glob("events-segment-*.jsonl")), (
        "control failed: rotation never archives, so the skip proved nothing"
    )


def _write_dated_transcript(
    tmp_path: Path, session_id: str, calls: list[tuple[str, str, str]]
) -> Path:
    """Build a Claude Code transcript with explicit ISO timestamps per call.
    calls: (tool_name, file_path, iso_ts)
    """
    lines = []
    for i, (tool, path, iso_ts) in enumerate(calls):
        tuid = f"toolu_{i:04d}"
        lines.append({
            "type": "assistant",
            "sessionId": session_id,
            "cwd": "/proj",
            "timestamp": iso_ts,
            "message": {
                "model": "claude-opus-5",
                "content": [{
                    "type": "tool_use", "id": tuid, "name": tool,
                    "input": {"file_path": path} if path else {},
                }],
            },
        })
        lines.append({
            "type": "user",
            "sessionId": session_id,
            "timestamp": iso_ts,
            "message": {
                "content": [{
                    "type": "tool_result", "tool_use_id": tuid,
                    "is_error": False, "content": "ok",
                }],
            },
        })
    p = tmp_path / f"{session_id}.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
    return p


@pytest.fixture
def log(tmp_path, monkeypatch):
    """A temporary log with one transcript holding a 20-day-old and a
    1-day-old event. Returns run(*argv) -> sorted ids of every recorded line."""
    from datetime import datetime, timedelta, timezone
    import backfill
    import event_log
    import maintain

    now = datetime.now(timezone.utc)
    ts = [(now - timedelta(days=d)).strftime("%Y-%m-%dT%H:%M:%SZ") for d in (20, 1)]
    monkeypatch.setattr(backfill, "DATA_DIR", tmp_path)
    monkeypatch.setattr(backfill, "EVENTS_FILE", tmp_path / "events.jsonl")
    monkeypatch.setattr(backfill, "LOCK_FILE", tmp_path / ".rotate.lock")
    monkeypatch.setattr(maintain, "ROTATE_SIZE_BYTES", 0)
    t = _write_dated_transcript(tmp_path, "sess", [
        ("Read", "/old.py", ts[0]), ("Edit", "/new.py", ts[1]),
    ])
    monkeypatch.setattr(backfill, "find_claude_code_sessions", lambda: [t])
    monkeypatch.setattr(backfill, "find_codex_sessions", lambda: [])
    monkeypatch.setattr(backfill, "find_openclaw_sessions", lambda: [])

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["backfill.py", "--quiet", *argv])
        backfill.main()
        return sorted(
            json.loads(line)["id"]
            for line in event_log.iter_event_lines(tmp_path / "events.jsonl")
        )

    return run


@pytest.mark.parametrize("argv", [[], ["--days", "2"], ["--days", "30"]])
@pytest.mark.parametrize("quiet_secs", [3600, 0], ids=["plain", "gz"])
def test_backfill_after_rotation_adds_no_duplicates(log, tmp_path, monkeypatch, argv, quiet_secs):
    import maintain

    monkeypatch.setattr(maintain, "QUIET_SECS", quiet_secs)
    before = log()
    assert len(before) == 2
    maintain.rotate_events(tmp_path)
    assert not (tmp_path / "events.jsonl").exists()
    assert log(*argv) == before


def test_days_window_reaches_unseen_older_events(log):
    assert len(log("--days", "2")) == 1
    assert len(log("--days", "30")) == 2


@pytest.mark.parametrize("quiet_secs", [None, 3600, 0], ids=["live", "plain", "gz"])
def test_every_reader_counts_every_timestamp_form(log, tmp_path, monkeypatch, quiet_secs):
    """Real Codex parser -> backfill -> each reader's own numbers. Codex
    passes a transcript's timestamp through as it finds it."""
    from datetime import datetime, timedelta, timezone
    import analyze
    import backfill
    import maintain
    import rig
    import summarize

    now = datetime.now(timezone.utc)
    recent, old = now - timedelta(hours=2), now - timedelta(days=9)
    stamps = [
        int(recent.timestamp() * 1000),
        recent.timestamp() * 1000,
        recent.strftime("%Y-%m-%dT%H:%M:%SZ"),
        recent.strftime("%Y-%m-%dT%H:%M:%S.123456+00:00"),
        recent.strftime("%Y-%m-%dT%H:%M:%S"),
        recent.astimezone(timezone(timedelta(hours=5))).isoformat(),
        int(old.timestamp() * 1000),
        old.strftime("%Y-%m-%dT%H:%M:%SZ"),
    ]
    rollout = tmp_path / "rollout-x.jsonl"
    rollout.write_text("".join(json.dumps(r) + "\n" for r in [
        {"timestamp": stamps[0], "type": "session_meta", "payload": {"cwd": "/p"}},
        *({"timestamp": ts, "type": "response_item", "payload": {
            "type": "function_call", "name": "mcp__srv__do", "arguments": "{}",
            "call_id": f"c{i}"}} for i, ts in enumerate(stamps)),
    ]))
    monkeypatch.setattr(backfill, "find_claude_code_sessions", lambda: [])
    monkeypatch.setattr(backfill, "find_codex_sessions", lambda: [rollout])
    ids = log("--days", "2")
    assert len(ids) == 8
    if quiet_secs is not None:
        monkeypatch.setattr(maintain, "QUIET_SECS", quiet_secs)
        maintain.rotate_events(tmp_path)
    assert log("--days", "2") == ids

    events_file = tmp_path / "events.jsonl"
    monkeypatch.setattr(summarize, "EVENTS_FILE", events_file)
    monkeypatch.setattr(analyze, "EVENTS_FILE", events_file)
    week = summarize.load_events(days=7, project="/p")
    assert len(week) == 6
    assert len(analyze.load_all_events(since=now - timedelta(days=7))) == 6
    assert len(analyze.load_all_events(since=now - timedelta(days=30))) == 8
    usage, _skills, scanned = rig.collect_usage(events_file, now, [])
    assert scanned == 8
    (server,) = usage.values()
    assert server["calls_30d"] == 8
    assert abs(server["last_used"] - recent) < timedelta(seconds=2)


def _counts(tmp_path, monkeypatch, project="/p"):
    """What each reader reports for the log in tmp_path."""
    from datetime import datetime, timedelta, timezone
    import analyze
    import rig
    import summarize

    now = datetime.now(timezone.utc)
    events_file = tmp_path / "events.jsonl"
    monkeypatch.setattr(summarize, "EVENTS_FILE", events_file)
    monkeypatch.setattr(analyze, "EVENTS_FILE", events_file)
    tools = summarize.compute_tool_statistics(summarize.load_events(project=project))["tools"]
    analysis = analyze.run_analysis(since=now - timedelta(days=200), tz=timezone.utc)
    usage, _skills, _scanned = rig.collect_usage(events_file, now, [])
    return (
        sum(t["calls"] for t in tools.values()),
        analysis["event_count"],
        sum(u["calls_total"] for u in usage.values()),
    )


def test_archives_of_older_versions_are_never_counted(tmp_path, monkeypatch):
    """Before 0.4.5, backfill could record an archived call again, with a
    corrected error or, across 0.4.1, another id. Only the later copy counts,
    as in those versions."""
    import gzip
    import time
    import maintain

    def event(eid, error=None):
        return json.dumps({
            "v": 1, "id": eid, "ts": int(time.time() * 1000) - 5000, "event": "ToolUse",
            "tool": "mcp__s__do", "project": "/p", "error": error, "session": "sess"}) + "\n"

    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    old = tmp_path / f"events-archive-{stamp}.jsonl.gz"
    content = gzip.compress((event("sess-t1") + event("sess-2")).encode())
    old.write_bytes(content)
    (tmp_path / "events.jsonl").write_text(event("sess-t1", "boom") + event("sess-t2"))
    monkeypatch.setattr(maintain, "ROTATE_SIZE_BYTES", 0)
    monkeypatch.setattr(maintain, "QUIET_SECS", 0)
    for _state in ("live", "rotated"):
        assert _counts(tmp_path, monkeypatch) == (2, 2, 2)
        import summarize
        tools = summarize.compute_tool_statistics(summarize.load_events(project="/p"))["tools"]
        assert tools["mcp__s__do"]["errors"] == 1
        maintain.rotate_events(tmp_path)
    assert old.read_bytes() == content


def test_structured_fields_do_not_stop_the_readers(tmp_path, monkeypatch):
    """hook.sh records tool_input.skill as it is, and an MCP tool may take an
    object there."""
    import time

    good = {"v": 1, "id": "a-1", "ts": int(time.time() * 1000), "event": "PostToolUse",
            "tool": "mcp__s__do", "project": "/p", "error": None, "source": "claude-code"}
    odd = [{**good, "id": f"a-{i}", field: value} for i, (field, value) in enumerate(
        [(f, v) for f in ("skill", "file", "model", "source", "session")
         for v in ({"k": [1]}, ["x"], 7, None, True)], 2)]
    (tmp_path / "events.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in [good, *odd]))
    assert _counts(tmp_path, monkeypatch) == (26, 26, 26)


@pytest.mark.parametrize("content", [b"not gzip", b""], ids=["corrupt", "empty"])
def test_unreadable_archive_stops_backfill(log, tmp_path, capsys, content):
    """Its ids are unknown, so writing could duplicate events."""
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    (tmp_path / f"events-segment-{stamp}.jsonl.gz").write_bytes(content)
    assert log() == []
    assert "backfill skipped" in capsys.readouterr().err
    import backfill
    os.close(backfill.acquire_rotate_lock(timeout=0))  # lock was released


def test_load_existing_ids_streams_without_read_text(tmp_path, monkeypatch):
    """load_existing_ids must stream instead of reading the whole file into memory."""
    import backfill

    events_file = tmp_path / "events.jsonl"
    events_file.write_text(json.dumps({"id": "s1-t1", "event": "ToolUse"}) + "\n")
    monkeypatch.setattr(backfill, "EVENTS_FILE", events_file)

    def no_read_text(self, *args, **kwargs):
        raise AssertionError("load_existing_ids must stream, not call read_text")

    monkeypatch.setattr(Path, "read_text", no_read_text)
    assert backfill.load_existing_ids() == {"s1-t1"}
