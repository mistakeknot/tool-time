#!/usr/bin/env bash
# tool-time event logger
# Reads hook JSON from stdin, appends one JSONL line to events.jsonl
# On SessionStart, emits the maintenance digest (if fresh) or a stale-maintenance
# warning as session context
# On SessionEnd, detaches one background maintenance pipeline and returns fast
set -uo pipefail
umask 077  # the log holds project and file paths: keep it private to the user
trap 'exit 0' ERR

DATA_DIR="$HOME/.claude/tool-time"
EVENTS_FILE="$DATA_DIR/events.jsonl"
PLUGIN_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

mkdir -p "$DATA_DIR"

# Read stdin once
INPUT=$(cat)

EVENT_NAME=$(echo "$INPUT" | jq -r '.hook_event_name // ""')

# SessionEnd has no tool to log — handle it specially: detach ONE background
# pipeline (new session via python3 start_new_session=True so it survives both
# fast hook return and a hook-timeout process-group kill, on macOS and Linux),
# remove this session's seq file in the foreground, and exit immediately before
# the per-tool JSONL write below.
#
# The background pipeline runs steps sequentially in one job:
#   1. summarize.py (inherits our cwd for project-scoped 7-day stats)
#   2. upload.py (only if summarize.py succeeded)
#   3. .seq-* orphan GC (>7d)
#   4. maintain.py (ALWAYS — owns rotation and digest tripwires)
#   5. backfill.py --days 2 --quiet (rate-limited to once per 6h; supplies
#      error-observable `event:"ToolUse"` records from transcripts)
#   6. edit_stats.py --days 7 (skipped while its output is under 24h old)
# A failure in any step must not stop later steps. Paths are passed as argv,
# never interpolated into a shell command string.
if [ "$EVENT_NAME" = "SessionEnd" ]; then
  python3 -c '
import subprocess, sys
subprocess.Popen(
    sys.argv[1:],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
' bash -c '
    plugin_root="$1"
    data_dir="$2"
    if python3 "$plugin_root/summarize.py"; then
      python3 "$plugin_root/upload.py" || true
    fi
    find "$data_dir" -maxdepth 1 -name ".seq-*" -mtime +7 -delete || true
    python3 "$plugin_root/maintain.py" || true
    backfill_stamp="$data_dir/.backfill-last"
    if [ ! -f "$backfill_stamp" ] || [ -z "$(find "$backfill_stamp" -mmin -360 2>/dev/null)" ]; then
      touch "$backfill_stamp" || true
      python3 "$plugin_root/backfill.py" --days 2 --quiet || true
    fi
    edit_stats_file="$data_dir/edit_stats.json"
    if [ ! -s "$edit_stats_file" ] || [ -z "$(find "$edit_stats_file" -mmin -1440 2>/dev/null)" ]; then
      python3 "$plugin_root/edit_stats.py" --days 7 --out "$edit_stats_file" || true
    fi
  ' _ "$PLUGIN_ROOT" "$DATA_DIR" || true
  SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // ""')
  if [ -n "$SESSION_ID" ]; then
    rm -f "$DATA_DIR/.seq-${SESSION_ID}"
  fi
  exit 0
fi

# SessionStart has no tool to log either — instead, surface the maintenance
# digest as session context (SessionStart hook stdout is attached to the new
# session). Print a fresh (<48h), non-empty digest unchanged; if events.jsonl
# was modified within 24h while digest.txt is missing (>1 MB log, avoiding
# fresh-install noise) or >48h old, warn that maintenance has not run.
if [ "$EVENT_NAME" = "SessionStart" ]; then
  DIGEST_FILE="$DATA_DIR/digest.txt"
  if [ -f "$DIGEST_FILE" ] && [ -n "$(find "$DIGEST_FILE" -mmin -2880 2>/dev/null)" ]; then
    if [ -s "$DIGEST_FILE" ]; then
      cat "$DIGEST_FILE"
    fi
  elif [ -f "$EVENTS_FILE" ] && [ -n "$(find "$EVENTS_FILE" -mmin -1440 2>/dev/null)" ]; then
    if [ -f "$DIGEST_FILE" ] || [ -n "$(find "$EVENTS_FILE" -size +1048576c 2>/dev/null)" ]; then
      echo "tool-time: maintenance has not run recently — run /tool-time to investigate"
    fi
  fi
  exit 0
fi

# Skip remaining non-tool events early — they have no tool to log and tripping
# the SEQ-file logic on those caused stderr noise (saves ~789b of
# session-prefix attachment per session).
case "$EVENT_NAME" in
  PreToolUse|PostToolUse|UserPromptSubmit|Stop|SubagentStop) ;;
  *) exit 0 ;;
esac

# Session id is the only field that must transit a shell variable (seq-file
# logic below); extracting a single field has no shift risk. Everything else
# stays inside jq — the old multi-field newline-delimited extract collapsed
# consecutive delimiters on empty fields via 'read -a', shifting later values
# into the wrong keys (Read file paths landed in "skill" in production).
SESSION_ID=$(echo "$INPUT" | jq -r '.session_id // ""')

# Sequence counter per session. Read-increment-write is NOT atomic: ids are
# unique only under serial hook execution — parallel tool calls can produce
# duplicate ids, and downstream consumers tolerate collisions, so no locking.
SEQ_FILE="$DATA_DIR/.seq-${SESSION_ID}"
if [ -f "$SEQ_FILE" ]; then
  SEQ=$(( $(cat "$SEQ_FILE") + 1 ))
else
  SEQ=1
fi
echo "$SEQ" > "$SEQ_FILE"

TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
ID="${SESSION_ID}-${SEQ}"

# Build the complete JSONL line in a SINGLE jq pass over the original hook
# JSON. skill/file/model keys are included only when non-empty, so no logged
# field ever transits the shell.
#
# `error` is ALWAYS null on this path, deliberately. Two measured facts:
#
#   1. PostToolUse does not fire when a tool fails. Verified by deliberately
#      failing an Edit: the preceding Read logged an event, the failed Edit
#      logged nothing. A hook that only fires on success can never witness a
#      failure, so any error value produced here is a false positive.
#   2. The old heuristic (stringify tool_response, test /error|Error|ERROR/)
#      matched on tool payloads, not tool failures. A successful Edit's
#      tool_response embeds `originalFile` — the entire pre-edit file — so any
#      source file containing the substring "error" was logged as a failure.
#      Result across 209,982 historical events: 20,517 non-null error values,
#      0 of which contained `<tool_use_error>`. Every one was a misfiled
#      success, which is where the phantom "Edit error rate is 51%" digest
#      alert came from.
#
# Error truth lives in session transcripts, which carry an explicit `is_error`
# flag. parsers.py reads it, backfill.py lands it as `event:"ToolUse"` events,
# and summarize.py counts errors ONLY from those. See edit_stats.py for the
# per-call diagnostic. Do not reintroduce payload sniffing here.
LINE=$(echo "$INPUT" | jq -c \
  --arg id "$ID" \
  --arg ts "$TS" \
  '{v:1, id:$id, ts:$ts,
    event:(.hook_event_name // ""),
    tool:(.tool_name // ""),
    project:(.cwd // ""),
    error:null,
    source:"claude-code"}
   + (if (.tool_input.skill // "") != "" then {skill:.tool_input.skill} else {} end)
   + (if (.tool_input.file_path // .tool_input.path // "") != "" then {file:(.tool_input.file_path // .tool_input.path)} else {} end)
   + (if (.model // "") != "" then {model:.model} else {} end)')

# Atomic single-line write (under PIPE_BUF)
echo "$LINE" >> "$EVENTS_FILE"

# (SessionStart and SessionEnd are handled by the early-return branches above
# — sylveste-63ha)
