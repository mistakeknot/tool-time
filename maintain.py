#!/usr/bin/env python3
"""tool-time maintenance.

Runs on SessionEnd (after summarize.py has refreshed stats.json) to do
housekeeping: rotate an oversized events.jsonl into a gzip archive, write
a small digest.txt of surfacing signals for SessionStart, and GC stale
.seq-* session counters.

Unlike summarize.py (pure data preparation), this script owns a few
minimal surfacing thresholds — they mirror the flagging thresholds in
skills/tool-time/SKILL.md and exist only to decide whether SessionStart
says anything at all. The /tool-time skill does the real analysis.

Contract: never crashes the SessionEnd hook — every step is guarded and
the script always exits 0.
"""

import gzip
import json
import os
import sys
import tempfile
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from event_log import ACTIVE_DAYS, is_before_cutoff_fast

try:
    import fcntl
except ImportError:  # non-POSIX — rotation runs unlocked rather than crashing
    fcntl = None  # type: ignore[assignment]

DATA_DIR = Path.home() / ".claude" / "tool-time"

# Rotation: keep events.jsonl small (ACTIVE_DAYS = 10; stats need 7) and move
# older or malformed lines into self-contained gzip archives. Never deletes an
# archive. Rate-limited to at most once per 24h via .rotate-last.
ROTATE_SIZE_BYTES = 50 * 1024 * 1024
ROTATE_INTERVAL_SECS = 24 * 3600
ROTATE_STAMP_NAME = ".rotate-last"
PENDING_ARCHIVE_GLOB = "events-archive-*.jsonl.gz.pending"
_PENDING_SAMPLE_LINES = 10
_COPY_CHUNK_BYTES = 64 * 1024
_MAX_CATCHUP_SYNCS = 10
_LATE_APPEND_SECS = 0.05  # how long an append may sit between open and write

# Digest tripwires (surfacing heuristics only — see module docstring)
FRESH_EVENTS_HOURS = 24
STALE_STATS_DAYS = 7
EMPTY_TOOLS_MIN_EVENTS = 100  # empty tools map only alarming with real volume
ERROR_RATE_THRESHOLD = 0.15   # SKILL.md flags ~10%; the digest stays quieter
MIN_CALLS = 20                # ignore small samples
# Edit-diagnostic tripwire. Measured baseline over 6,883 transcripts / 30d is
# ~2.3% overall, so 5% is a genuine regression rather than a restatement of
# normal. Kept separate from ERROR_RATE_THRESHOLD, which reads a different
# source with a different denominator.
EDIT_FAILURE_THRESHOLD = 0.05
EDIT_MIN_CALLS = 200
EDIT_STATS_MAX_AGE_DAYS = 3
# Error measurement is supplied solely by backfill.py's transcript events.
# If that stops, every `errors` reverts to None and each tripwire below skips
# its tool as unmeasured — silently, and indistinguishably from healthy. This
# floor is the volume above which "zero error-observable calls" means the
# pipeline died rather than the machine being idle.
UNMEASURED_MIN_CALLS = 200
ZERO_USE_MIN = 3              # rig.json zero_use entries before surfacing
RIG_MIN_EVENTS_SCANNED = 1000  # zero_use meaningless on a fresh install
RIG_MAX_AGE_DAYS = 30          # a stale rig.json shouldn't nag forever
MAX_DIGEST_LINES = 2
DIGEST_PREFIX = "tool-time: "
DIGEST_TAIL_BYTES = 65536     # tail window scanned for event freshness

SEQ_GC_DAYS = 7
TMP_GC_DAYS = 1               # orphaned rotation temp files


def _parse_iso(ts_raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp to an aware UTC datetime, or None."""
    if not isinstance(ts_raw, str):
        return None
    try:
        ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts


def _line_ts(line: str) -> datetime | None:
    """Extract the event timestamp from a JSONL line, or None if malformed."""
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(ev, dict):
        return None
    return _parse_iso(ev.get("ts"))


def _load_json(path: Path) -> dict[str, Any] | None:
    """Load a JSON object from disk; None if missing, malformed, or not a dict."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _sanitize_utf8(raw_line: bytes) -> bytes:
    """Ensure raw_line is valid UTF-8, replacing any invalid byte sequences."""
    if raw_line.isascii():
        return raw_line
    try:
        raw_line.decode("utf-8")
        return raw_line
    except UnicodeDecodeError:
        return raw_line.decode("utf-8", errors="replace").encode("utf-8")


def _should_archive_line(
    raw_line: bytes, cutoff: datetime, cutoff_sec: bytes
) -> bool:
    """Decide whether a single complete line should be archived.

    Fast-path avoids full JSON parsing for lines whose UTC `"ts"` is strictly
    before `cutoff_sec` (whether valid or malformed, both archive). Lines at
    or after `cutoff_sec` — or without an unambiguous fast-path timestamp —
    are fully parsed so a malformed line with a recent fast-path timestamp is
    still archived, never kept and never dropped.
    """
    if is_before_cutoff_fast(raw_line, cutoff_sec):
        return True
    try:
        ev = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return True
    if not isinstance(ev, dict):
        return True
    ts = _parse_iso(ev.get("ts"))
    return ts is None or ts < cutoff


def _rotate_stamp_is_fresh(data_dir: Path) -> bool:
    """True when .rotate-last exists and is newer than ROTATE_INTERVAL_SECS."""
    if ROTATE_INTERVAL_SECS <= 0:
        return False
    stamp = data_dir / ROTATE_STAMP_NAME
    try:
        age = time.time() - stamp.stat().st_mtime
    except OSError:
        return False
    return age < ROTATE_INTERVAL_SECS


def _touch_rotate_stamp(data_dir: Path) -> None:
    """Record completion of a rotation pass in .rotate-last."""
    stamp = data_dir / ROTATE_STAMP_NAME
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stamp.write_text(now_iso + "\n")


def _next_archive_paths(data_dir: Path, stamp: str) -> tuple[Path, Path]:
    """Pick a collision-free (final, pending) archive pair for `stamp`."""
    archive_file = data_dir / f"events-archive-{stamp}.jsonl.gz"
    pending_file = data_dir / f"{archive_file.name}.pending"
    n = 1
    while archive_file.exists() or pending_file.exists():
        archive_file = data_dir / f"events-archive-{stamp}-{n}.jsonl.gz"
        pending_file = data_dir / f"{archive_file.name}.pending"
        n += 1
    return archive_file, pending_file


def _promote_pending(data_dir: Path, pending: Path) -> None:
    """Rename a completed .pending archive to its final .jsonl.gz name."""
    base_name = pending.name[: -len(".pending")]
    dest = data_dir / base_name
    if dest.exists():
        stem = base_name[: -len(".jsonl.gz")]
        n = 1
        while True:
            cand = data_dir / f"{stem}-{n}.jsonl.gz"
            if not cand.exists():
                dest = cand
                break
            n += 1
    os.replace(pending, dest)


def _reconcile_pending_archives(data_dir: Path, events_file: Path) -> None:
    """Resolve any leftover events-archive-*.jsonl.gz.pending files (lock held).

    A kill after writing .pending and before replacing events.jsonl leaves the
    archived lines still present in events.jsonl -> discard .pending.
    A kill after replacing events.jsonl and before promoting .pending leaves
    those lines absent from events.jsonl -> promote .pending to its final name.
    """
    pendings = sorted(data_dir.glob(PENDING_ARCHIVE_GLOB))
    if not pendings:
        return

    for pending in pendings:
        sample: set[bytes] = set()
        try:
            with gzip.open(pending, "rb") as gz:
                for raw_line in gz:
                    sample.add(raw_line.rstrip(b"\r\n"))
                    if len(sample) >= _PENDING_SAMPLE_LINES:
                        break
        except (OSError, EOFError, zlib.error):
            continue  # may be the only copy of its lines: never delete it

        if not sample:
            try:
                pending.unlink()
            except OSError:
                pass
            continue

        remaining = set(sample)
        if events_file.exists():
            try:
                with open(events_file, "rb") as f:
                    for raw_line in f:
                        norm = _sanitize_utf8(raw_line).rstrip(b"\r\n")
                        if norm in remaining:
                            remaining.discard(norm)
                            if not remaining:
                                break
            except OSError:
                continue  # leave pending intact for a future retry

        if not remaining:
            # Active file still holds these lines -> kill happened before replace.
            try:
                pending.unlink()
            except OSError:
                pass
        else:
            # Active file no longer holds these lines -> kill happened after replace.
            _promote_pending(data_dir, pending)


def rotate_events(data_dir: Path) -> None:
    """Stream-rotate events.jsonl once it exceeds ROTATE_SIZE_BYTES.

    Lines older than ACTIVE_DAYS (10; stats need 7) and malformed lines —
    including invalid UTF-8 sequences, sanitized with errors='replace' — move
    to a fresh, self-contained events-archive-<UTC stamp>.jsonl.gz. Runs at
    most once per 24h via .rotate-last (written only after a rotation pass
    completes) and never deletes an archive.

    Streaming & crash safety: lines are streamed in binary with constant
    memory. The archive is written via temp file + fsync + os.replace to a
    `.pending` name, then events.jsonl is replaced, then `.pending` is
    renamed to its final name. On any later locked run, leftover `.pending`
    archives are promoted if events.jsonl no longer holds their lines or
    discarded if it still does (even if events.jsonl is now below
    ROTATE_SIZE_BYTES).

    If nothing is old yet, we return WITHOUT creating temp files or rewriting
    events.jsonl (and still record .rotate-last so an all-recent >50 MB log is
    not rescanned on every SessionEnd).

    Concurrency: a non-blocking flock on .rotate.lock coordinates with other
    maintain.py runs and backfill.py (if the lock is busy, we skip silently
    without writing .rotate-last so the next SessionEnd retries). hook.sh
    appends without the lock; after filtering up to the initial file size and
    flushing/fsyncing both outputs, a catch-up loop copies anything appended
    since, and lines that reach the old file just after os.replace are carried
    over too. Only an append that stalls for more than _LATE_APPEND_SECS
    between opening and writing the file can still be lost.
    """
    events_file = data_dir / "events.jsonl"
    has_pending = any(data_dir.glob(PENDING_ARCHIVE_GLOB))
    if not has_pending:
        if not events_file.exists():
            return
        if events_file.stat().st_size <= ROTATE_SIZE_BYTES:
            return
        if _rotate_stamp_is_fresh(data_dir):
            return

    if fcntl is None:
        _rotate_locked(data_dir, events_file)
        return
    lock_fd = os.open(data_dir / ".rotate.lock", os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # another session or backfill holds the lock — skip silently
        _rotate_locked(data_dir, events_file)
    finally:
        os.close(lock_fd)  # releases the flock


def _copy_range(src_f: Any, dst_f: Any, end_offset: int) -> None:
    """Copy bytes [0, end_offset) from src_f into dst_f in fixed chunks."""
    if end_offset <= 0:
        return
    saved = src_f.tell()
    src_f.seek(0)
    remaining = end_offset
    while remaining > 0:
        chunk = src_f.read(min(_COPY_CHUNK_BYTES, remaining))
        if not chunk:
            break
        dst_f.write(chunk)
        remaining -= len(chunk)
    src_f.seek(saved)


def _rotate_locked(data_dir: Path, events_file: Path) -> None:
    """The streaming filter-catchup-replace body of rotate_events (lock held)."""
    _reconcile_pending_archives(data_dir, events_file)

    if not events_file.exists():
        return
    if events_file.stat().st_size <= ROTATE_SIZE_BYTES:
        return
    if _rotate_stamp_is_fresh(data_dir):
        return

    cutoff = datetime.now(timezone.utc) - timedelta(days=ACTIVE_DAYS)
    cutoff_sec = cutoff.strftime("%Y-%m-%dT%H:%M:%S").encode("ascii")

    archive_tmp_path: str | None = None
    keep_tmp_path: str | None = None
    archive_raw_f = None
    archive_gz = None
    keep_f = None

    try:
        with open(events_file, "rb") as src_f:
            initial_size = os.fstat(src_f.fileno()).st_size

            while True:
                line_start = src_f.tell()
                if line_start >= initial_size:
                    break
                raw_line = src_f.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    # Partial last line (mid-append or missing trailing newline).
                    # Leave it at line_start for the catch-up pass if we rotate.
                    src_f.seek(line_start)
                    break

                if _should_archive_line(raw_line, cutoff, cutoff_sec):
                    if archive_gz is None:
                        # Lazily allocate temp files only once an old line is seen.
                        a_fd, archive_tmp_path = tempfile.mkstemp(
                            dir=data_dir, prefix=".events-archive-", suffix=".tmp"
                        )
                        archive_raw_f = os.fdopen(a_fd, "wb")
                        archive_gz = gzip.GzipFile(fileobj=archive_raw_f, mode="wb")

                        k_fd, keep_tmp_path = tempfile.mkstemp(
                            dir=data_dir, prefix=".events-", suffix=".tmp"
                        )
                        keep_f = os.fdopen(k_fd, "wb")
                        _copy_range(src_f, keep_f, line_start)

                    archive_gz.write(_sanitize_utf8(raw_line))
                elif keep_f is not None:
                    keep_f.write(raw_line)

            if archive_gz is None:
                # Nothing to archive — leave events.jsonl untouched (see docstring).
                _touch_rotate_stamp(data_dir)
                return

            # 1. Finalize archive temp file -> fsync -> atomic move to .pending.
            archive_gz.close()
            archive_gz = None
            archive_raw_f.flush()
            os.fsync(archive_raw_f.fileno())
            archive_raw_f.close()
            archive_raw_f = None

            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            archive_file, archive_pending = _next_archive_paths(data_dir, stamp)
            os.replace(archive_tmp_path, archive_pending)
            archive_tmp_path = None

            # 2. Flush + fsync bulk kept lines BEFORE the catch-up loop so the
            # final window before os.replace is only the tiny delta (ms).
            keep_f.flush()
            os.fsync(keep_f.fileno())
            synced_to = keep_f.tell()

            # 3. Copy whatever hook.sh appended meanwhile. Sync before the next
            # check, never after the last one: an fsync can take a while on a
            # busy disk, and lines appended during it would be lost.
            tail = b"\n"
            syncs = 0
            while True:
                chunk = src_f.read(_COPY_CHUNK_BYTES)
                if chunk:
                    keep_f.write(chunk)
                    tail = chunk[-1:]
                    continue
                if tail != b"\n":
                    # Append still in flight, or a file with no final newline.
                    time.sleep(_LATE_APPEND_SECS)
                    rest = src_f.read()
                    keep_f.write(rest if rest.endswith(b"\n") else rest + b"\n")
                    tail = b"\n"
                    continue
                if keep_f.tell() == synced_to or syncs >= _MAX_CATCHUP_SYNCS:
                    break
                keep_f.flush()
                os.fsync(keep_f.fileno())
                synced_to = keep_f.tell()
                syncs += 1
            keep_f.close()
            keep_f = None

            # 4. Atomically replace events.jsonl, then promote .pending -> final.
            os.replace(keep_tmp_path, events_file)
            keep_tmp_path = None
            os.replace(archive_pending, archive_file)

            # 5. An append that opened the old file before the replace may have
            # landed there since: carry it over.
            time.sleep(_LATE_APPEND_SECS)
            late = src_f.read()
            if late:
                with open(events_file, "ab") as f:
                    f.write(late if late.endswith(b"\n") else late + b"\n")
            _touch_rotate_stamp(data_dir)
    except BaseException:
        for handle in (archive_gz, archive_raw_f, keep_f):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
        for tmp_path in (archive_tmp_path, keep_tmp_path):
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        raise


def has_fresh_events(data_dir: Path, hours: int = FRESH_EVENTS_HOURS) -> bool:
    """True if events.jsonl has any event newer than `hours`.

    Only scans the tail of the file (events are append-ordered), so the
    check stays cheap even on a large log.
    """
    events_file = data_dir / "events.jsonl"
    if not events_file.exists():
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    with open(events_file, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        f.seek(max(0, size - DIGEST_TAIL_BYTES))
        tail = f.read().decode("utf-8", errors="replace")
    for line in tail.splitlines():
        ts = _line_ts(line)
        if ts is not None and ts >= cutoff:
            return True
    return False


def build_digest_lines(data_dir: Path) -> list[str]:
    """Surfacing signals for SessionStart, priority-ordered, capped at
    MAX_DIGEST_LINES. Returns unprefixed lines; empty list means healthy."""
    lines: list[str] = []
    now = datetime.now(timezone.utc)
    stats = _load_json(data_dir / "stats.json")

    # (a) Pipeline self-check: fresh events but stale/empty stats means
    # summarize.py isn't keeping up — the hook chain may be broken.
    if has_fresh_events(data_dir):
        stale = stats is None
        if stats is not None:
            generated = _parse_iso(stats.get("generated"))
            total = stats.get("total_events")
            tools = stats.get("tools")
            if generated is None or generated < now - timedelta(days=STALE_STATS_DAYS):
                stale = True
            elif (
                isinstance(tools, dict)
                and not tools
                and isinstance(total, int)
                and total > EMPTY_TOOLS_MIN_EVENTS
            ):
                stale = True
        if stale:
            lines.append(
                "stats are stale/empty while events are fresh — pipeline may "
                "be broken; run /tool-time to investigate"
            )

    # (b0) Measurement self-check: are we able to see errors at all?
    #
    # Every tripwire below skips a tool whose `errors` is None, which is
    # correct — unmeasured is not zero. But applied to ALL tools it becomes
    # indistinguishable from a clean run: a dead backfill produces exactly
    # the same silence as a session with no failures. This fires on that
    # silence, so the absence of a signal is itself reported.
    if stats is not None:
        tools = stats.get("tools")
        if isinstance(tools, dict) and tools:
            calls = 0
            observed = 0
            for t in tools.values():
                if not isinstance(t, dict):
                    continue
                c = t.get("calls")
                o = t.get("error_observed_calls")
                if isinstance(c, int):
                    calls += c
                if isinstance(o, int):
                    observed += o
            if calls >= UNMEASURED_MIN_CALLS and observed == 0:
                lines.append(
                    f"error measurement is down — 0 of {calls:,} calls in 7d were "
                    "error-observable; backfill.py has not run (see CLAUDE.md)"
                )

    # (b) Error-rate tripwire: name the worst offender with numbers.
    if stats is not None:
        tools = stats.get("tools")
        worst: tuple[float, str, int, int] | None = None
        if isinstance(tools, dict):
            for name, t in tools.items():
                if not isinstance(t, dict):
                    continue
                # The denominator is error-observable calls, never total
                # calls: events from a source that cannot witness failures
                # belong in neither numerator nor denominator. `errors` is
                # None precisely when nothing was observable, so an
                # unmeasured tool is skipped rather than reported as clean.
                observed = t.get("error_observed_calls")
                errors = t.get("errors")
                if not isinstance(observed, int) or not isinstance(errors, int):
                    continue
                if observed < MIN_CALLS or errors / observed < ERROR_RATE_THRESHOLD:
                    continue
                rate = errors / observed
                if worst is None or rate > worst[0]:
                    worst = (rate, name, errors, observed)
        if worst is not None:
            rate, name, errors, observed = worst
            lines.append(
                f"{name} error rate is {round(rate * 100)}% ({errors}/{observed} "
                "observed calls in 7d) — run /tool-time to investigate"
            )

    # (b2) Edit-diagnostic tripwire, from edit_stats.json (transcript-derived,
    # the only source that can observe a tool failure). Names the dominant
    # failure cause rather than a bare rate: "52% not_read_first" tells you
    # what to change, "2.3% error rate" does not.
    edit_stats = _load_json(data_dir / "edit_stats.json")
    if edit_stats is not None:
        generated = _parse_iso(edit_stats.get("generated"))
        totals = edit_stats.get("totals")
        kinds = edit_stats.get("failure_kinds")
        if (
            isinstance(totals, dict)
            and isinstance(kinds, list)
            and kinds
            and generated is not None
            and generated >= now - timedelta(days=EDIT_STATS_MAX_AGE_DAYS)
        ):
            resolved = totals.get("resolved_calls")
            failure_rate = totals.get("failure_rate")
            # failure_rate is None when nothing resolved — not a clean run.
            if (
                isinstance(resolved, int)
                and resolved >= EDIT_MIN_CALLS
                and isinstance(failure_rate, (int, float))
                and failure_rate >= EDIT_FAILURE_THRESHOLD
            ):
                top = kinds[0]
                if isinstance(top, dict) and top.get("kind"):
                    share = top.get("share_of_failures")
                    share_txt = f"{round(share * 100)}%" if isinstance(share, (int, float)) else "most"
                    lines.append(
                        f"edit failures {round(failure_rate * 100)}% of {resolved:,} calls in 7d — "
                        f"{share_txt} are {top['kind']} — run edit_stats.py"
                    )

    # (c) Rig tripwire: rig.json is written by rig.py and may not exist.
    # Gated on volume + freshness: a fresh install scans ~0 events, which
    # puts every registered server in zero_use — without the gate the
    # banner would fire at every session start indefinitely.
    rig = _load_json(data_dir / "rig.json")
    if rig is not None:
        meta = rig.get("meta")
        scanned = meta.get("events_scanned") if isinstance(meta, dict) else None
        rig_generated = _parse_iso(meta.get("generated")) if isinstance(meta, dict) else None
        if (
            isinstance(scanned, int)
            and scanned >= RIG_MIN_EVENTS_SCANNED
            and rig_generated is not None
            and rig_generated >= now - timedelta(days=RIG_MAX_AGE_DAYS)
        ):
            zero_use = rig.get("zero_use")
            if isinstance(zero_use, list) and len(zero_use) >= ZERO_USE_MIN:
                lines.append(
                    f"{len(zero_use)} MCP servers registered but unused in 30d "
                    "— run /tool-time rig"
                )

    return lines[:MAX_DIGEST_LINES]


def write_digest(data_dir: Path) -> None:
    """Write digest.txt (overwrite; empty when healthy so SessionStart
    stays silent)."""
    lines = build_digest_lines(data_dir)
    content = "".join(DIGEST_PREFIX + line + "\n" for line in lines)
    (data_dir / "digest.txt").write_text(content)


def gc_seq_files(data_dir: Path) -> None:
    """Delete .seq-* session counters older than SEQ_GC_DAYS.

    hook.sh also cleans these on SessionEnd; double coverage is fine and
    this catches non-hook invocations.
    """
    cutoff = time.time() - SEQ_GC_DAYS * 86400
    for path in data_dir.glob(".seq-*"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def gc_tmp_files(data_dir: Path) -> None:
    """Delete orphaned .events-*.tmp and .stats-*.tmp temp files older than
    TMP_GC_DAYS.

    rotate_events and summarize unlink their temp files on Python errors, but
    a hard kill (or power loss) between mkstemp and os.replace can strand one.
    Never touches events-archive-*.jsonl.gz.pending files.
    """
    cutoff = time.time() - TMP_GC_DAYS * 86400
    for pattern in (".events-*.tmp", ".stats-*.tmp"):
        for path in data_dir.glob(pattern):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue


def main() -> None:
    # Each step is guarded independently so one failure doesn't skip the
    # rest — this script must never crash the SessionEnd hook.
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    try:
        rotate_events(DATA_DIR)
    except Exception:
        pass
    try:
        write_digest(DATA_DIR)
    except Exception:
        pass
    try:
        gc_seq_files(DATA_DIR)
    except Exception:
        pass
    try:
        gc_tmp_files(DATA_DIR)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
