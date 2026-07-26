#!/usr/bin/env python3
# =============================================================================
#  keylogarithm dashboard — tiny local HTTP UI for the C++ daemon
#  ---------------------------------------------------------------------------
#  Author : Claude Opus 4.7 · kyuubaude 🦊 (commissioned by Ani)
#
#  This file is the entire dashboard: an HTTP proxy that bridges the browser
#  (which can't talk to AF_UNIX sockets) to the C++ daemon's socket at
#  ~/.plerooma/logger.sock. The HTML / CSS / JS for the page itself is
#  embedded at the bottom of this file as a single string.
#
#  Runs on 127.0.0.1:9876 by default — bookmark it.
#
#  Zero third-party dependencies; uses only the Python 3.10+ stdlib.
# =============================================================================

from __future__ import annotations

import json
import os
import socket
import sqlite3
import sys
from dataclasses import dataclass, asdict
from datetime import date as DateT, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse, parse_qs

# -----------------------------------------------------------------------------
#  Configuration
# -----------------------------------------------------------------------------

# Self-contained project layout: all runtime state lives at <project>/data/.
# We derive <project> from this file's location (dashboard.py sits at the
# repo root, so its parent dir IS the project root).
PROJECT_DIR    = Path(__file__).resolve().parent
STATE_DIR      = PROJECT_DIR / "data"
SOCKET_PATH    = STATE_DIR / "logger.sock"
DB_PATH        = STATE_DIR / "keylogger.db"
LISTEN_HOST    = "127.0.0.1"
LISTEN_PORT    = 9876
SOCKET_TIMEOUT = 2.0    # seconds; the daemon should answer in < 1ms
MAX_REQ_BYTES  = 64 * 1024


# -----------------------------------------------------------------------------
#  Unix socket client — one connection per request (cheap, ~0.1ms locally)
# -----------------------------------------------------------------------------

class DaemonOfflineError(RuntimeError):
    """Raised when the daemon socket isn't reachable."""


def call_logger(req: dict[str, Any]) -> dict[str, Any]:
    """Send an NDJSON request to the daemon, return its NDJSON reply.

    Raises DaemonOfflineError if the socket is missing or refuses connection.
    """
    if not SOCKET_PATH.exists():
        raise DaemonOfflineError(f"socket not present at {SOCKET_PATH}")

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(SOCKET_TIMEOUT)
    try:
        try:
            s.connect(str(SOCKET_PATH))
        except (ConnectionRefusedError, FileNotFoundError, OSError) as e:
            raise DaemonOfflineError(f"connect failed: {e}") from e

        payload = (json.dumps(req) + "\n").encode("utf-8")
        s.sendall(payload)

        # Read up to a newline (NDJSON line-delimited).
        buf = bytearray()
        while b"\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_REQ_BYTES:
                raise RuntimeError("daemon response too large")
        line, _, _ = buf.partition(b"\n")
        if not line:
            raise RuntimeError("empty response from daemon")
        return json.loads(line.decode("utf-8"))
    finally:
        try:
            s.close()
        except OSError:
            pass


# -----------------------------------------------------------------------------
#  SQLite reader — opens the daemon's DB read-only. WAL mode (set by the
#  daemon) means concurrent reads + the daemon's writes don't contend.
# -----------------------------------------------------------------------------

def _ro_connect() -> sqlite3.Connection | None:
    """Open the events DB read-only. Returns None if it doesn't exist yet."""
    if not DB_PATH.exists():
        return None
    try:
        # mode=ro: read-only; immutable=0: still see the writer's appends.
        uri = f"file:{DB_PATH}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def query_events(limit: int = 50, key_down_only: bool = True) -> list[dict[str, Any]]:
    """Return the N most recent events (default: keyDown only, newest first)."""
    conn = _ro_connect()
    if conn is None:
        return []
    try:
        where = "WHERE event_type = 10" if key_down_only else ""
        rows = conn.execute(
            f"""
            SELECT id, ts_unix_us, event_type, keycode, characters,
                   modifier_flags, is_repeat, app_bundle_id, source_pid
            FROM events
            {where}
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, min(limit, 500)),),
        ).fetchall()
        return [
            {
                "id":         r["id"],
                "ts":         r["ts_unix_us"],
                "type":       r["event_type"],
                "keycode":    r["keycode"],
                "characters": r["characters"],
                "mod_flags":  r["modifier_flags"],
                "is_repeat":  bool(r["is_repeat"]),
                "app":        r["app_bundle_id"],
                "src_pid":    r["source_pid"],
            }
            for r in rows
        ]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def query_app_summary(limit: int = 10, since_us: int | None = None) -> list[dict[str, Any]]:
    """Top apps by keyDown count, optionally within a recent time window."""
    conn = _ro_connect()
    if conn is None:
        return []
    try:
        if since_us is not None:
            rows = conn.execute(
                """
                SELECT app_bundle_id, COUNT(*) AS cnt
                FROM events
                WHERE event_type = 10 AND ts_unix_us >= ?
                GROUP BY app_bundle_id
                ORDER BY cnt DESC
                LIMIT ?
                """,
                (since_us, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT app_bundle_id, COUNT(*) AS cnt
                FROM events
                WHERE event_type = 10
                GROUP BY app_bundle_id
                ORDER BY cnt DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [{"app": r["app_bundle_id"], "count": r["cnt"]} for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def query_totals() -> dict[str, Any]:
    """Aggregate stats — total rows, distinct apps, time span covered."""
    conn = _ro_connect()
    if conn is None:
        return {}
    try:
        r = conn.execute(
            """
            SELECT
              COUNT(*)                              AS total,
              COUNT(DISTINCT app_bundle_id)         AS apps,
              MIN(ts_unix_us)                       AS first_ts,
              MAX(ts_unix_us)                       AS last_ts,
              SUM(CASE WHEN event_type = 10 THEN 1 ELSE 0 END) AS keydowns
            FROM events
            """
        ).fetchone()
        return {
            "total":    r["total"],
            "keydowns": r["keydowns"],
            "apps":     r["apps"],
            "first_ts": r["first_ts"],
            "last_ts":  r["last_ts"],
        }
    except sqlite3.Error:
        return {}
    finally:
        conn.close()


def query_hour_histogram() -> list[int]:
    """Count of keyDown events bucketed by hour-of-day in local time.

    Returns a 24-element list; index 0 = midnight, index 23 = 11pm.
    """
    conn = _ro_connect()
    if conn is None:
        return [0] * 24
    try:
        rows = conn.execute(
            """
            SELECT CAST(strftime('%H', ts_unix_us / 1000000, 'unixepoch', 'localtime') AS INTEGER) AS hour,
                   COUNT(*) AS cnt
            FROM events
            WHERE event_type = 10
            GROUP BY hour
            ORDER BY hour
            """
        ).fetchall()
        out = [0] * 24
        for r in rows:
            h = r["hour"]
            if h is not None and 0 <= h < 24:
                out[h] = r["cnt"]
        return out
    except sqlite3.Error:
        return [0] * 24
    finally:
        conn.close()


def query_wpm(window_seconds: int = 10) -> dict[str, Any]:
    """Live WPM over the last N seconds.

    Counts keyDown events with a non-empty character payload, ignoring Cmd or
    Ctrl-modified events (which are app shortcuts, not typing).
    Standard convention: 5 chars = 1 word, so WPM = chars × 60 / window / 5.
    """
    conn = _ro_connect()
    if conn is None:
        return {"wpm": 0.0, "chars": 0, "window_seconds": window_seconds}
    try:
        import time as _time
        now_us = int(_time.time() * 1_000_000)
        cutoff = now_us - window_seconds * 1_000_000
        r = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM events
            WHERE event_type = 10
              AND ts_unix_us >= ?
              AND characters IS NOT NULL
              AND length(characters) > 0
              AND (modifier_flags & 0x140000) = 0
            """,
            (cutoff,),
        ).fetchone()
        chars = (r["cnt"] if r and r["cnt"] is not None else 0)
        wpm = chars * 60.0 / max(1, window_seconds) / 5.0
        return {
            "wpm": round(wpm, 1),
            "chars": chars,
            "window_seconds": window_seconds,
        }
    except sqlite3.Error:
        return {"wpm": 0.0, "chars": 0, "window_seconds": window_seconds}
    finally:
        conn.close()


# Bitmask shorthand for the keystroke replay below.
_MOD_CTRL = 0x00040000
_MOD_CMD  = 0x00100000


def query_recent_text(limit: int = 500) -> str:
    """Replay the last N keyDown events into a string of what was *typed*.

    Algorithm:
      • Fetch the last N keyDown events in chronological order.
      • Skip Cmd/Ctrl-modified events (shortcuts, not typing).
      • Backspace (keycode 51) pops the most recent char from the buffer.
      • Other control codes are dropped (we keep \\n and \\t as real chars).
      • Everything else is appended.

    The result is an approximation of "what the user actually visibly wrote"
    in the recent past — useful for the /live view's rolling-text panel.
    """
    conn = _ro_connect()
    if conn is None:
        return ""
    try:
        rows = conn.execute(
            """
            SELECT keycode, characters, modifier_flags
            FROM events
            WHERE event_type = 10
            ORDER BY id DESC
            LIMIT ?
            """,
            (max(1, min(limit, 2000)),),
        ).fetchall()
        events = list(reversed(rows))  # chronological
        buf: list[str] = []
        for e in events:
            mod = e["modifier_flags"] or 0
            kc  = e["keycode"]
            ch  = e["characters"]
            if mod & (_MOD_CMD | _MOD_CTRL):
                continue
            if kc == 51:  # backspace
                if buf:
                    buf.pop()
                continue
            if kc == 117:  # forward-delete — can't meaningfully render
                continue
            if not ch:
                continue
            cp = ord(ch[0])
            # Keep \n (LF), \r (CR), \t (tab); drop other control codes + DEL.
            if cp < 32 and ch not in ("\n", "\r", "\t"):
                continue
            if cp == 127:
                continue
            buf.append(ch)
        return "".join(buf)
    except sqlite3.Error:
        return ""
    finally:
        conn.close()


# =============================================================================
#  Corpus extraction — turn raw keystroke events into prose blocks.
#  -----------------------------------------------------------------------------
#  Block model: each block is a *contiguous* typing run in one app, with no
#  long gaps. Block boundaries fire on (a) a gap exceeding the "block break"
#  threshold, or (b) a foreground-app switch.
#
#  Within a block, gaps in the "paragraph" range insert "\n\n" into the text;
#  shorter gaps are silent (the text just continues).
# =============================================================================

# Default thresholds. Tunable via /blocks?inline_ms=...&pause_ms=...&...
# Ani-tuned: inline goes up to 6s because Ani frequently takes mid-sentence
# thinking pauses.
DEFAULT_THRESHOLDS: dict[str, int] = {
    "inline_ms":     6_000,        # ≤6s: same block, no break in text
    "paragraph_ms": 30_000,        # 6s–30s: same block, "\n\n"
    "pause_ms":    300_000,        # 30s–5min: new block, "pause" gap-kind
    "section_ms": 3_600_000,       # 5min–1h: new block, "section" gap-kind
    #                 > 1h: new block, "session" gap-kind
}


@dataclass
class Block:
    start_ts_us: int
    end_ts_us: int
    app_bundle_id: str
    app_name: str
    text: str
    gap_since_prev_us: int   # 0 for the first block of the day
    gap_kind: str            # "first" | "app-switch" | "pause" | "section" | "session"
    triggered_by_app_switch: bool


def _local_day_bounds_us(date_str: str) -> tuple[int, int]:
    """Return (start_unix_us, end_unix_us) for a local-time YYYY-MM-DD date."""
    start = datetime.fromisoformat(f"{date_str}T00:00:00")
    end   = start + timedelta(days=1)
    return int(start.timestamp() * 1_000_000), int(end.timestamp() * 1_000_000)


def _app_name_resolver(conn: sqlite3.Connection):
    """Return a cached lookup from bundle_id → friendly app name."""
    cache: dict[str, str] = {}
    def resolve(bid: str) -> str:
        if not bid:
            return ""
        if bid in cache:
            return cache[bid]
        row = conn.execute(
            "SELECT app_name FROM context_events "
            "WHERE app_bundle_id = ? AND app_name IS NOT NULL "
            "ORDER BY id DESC LIMIT 1",
            (bid,),
        ).fetchone()
        name = row["app_name"] if row else bid
        cache[bid] = name
        return name
    return resolve


def segment_blocks(date_str: str, thresholds: dict[str, int] | None = None) -> list[Block]:
    """Walk a day's events chronologically and emit a list of Block objects."""
    th = dict(DEFAULT_THRESHOLDS)
    if thresholds:
        th.update(thresholds)
    INLINE_US    = th["inline_ms"]    * 1000
    PARAGRAPH_US = th["paragraph_ms"] * 1000
    PAUSE_US     = th["pause_ms"]     * 1000
    SECTION_US   = th["section_ms"]   * 1000

    conn = _ro_connect()
    if conn is None:
        return []

    blocks: list[Block] = []

    try:
        resolve_name = _app_name_resolver(conn)
        start_us, end_us = _local_day_bounds_us(date_str)
        rows = conn.execute(
            """
            SELECT id, ts_unix_us, keycode, characters, modifier_flags, app_bundle_id
            FROM events
            WHERE event_type = 10
              AND ts_unix_us >= ? AND ts_unix_us < ?
            ORDER BY ts_unix_us ASC
            """,
            (start_us, end_us),
        ).fetchall()

        cur_text: list[str] = []
        cur_app: str | None = None
        cur_start_us: int | None = None
        last_event_ts: int | None = None
        prev_block_end_us: int | None = None

        # Each block carries the gap_kind that *preceded* it — i.e. how it
        # was reached from the previous block. The first block of a day has
        # gap_kind = "first". When we trigger a new block, we record the
        # kind THAT TRANSITION represents, and use it when flushing the
        # NEXT block.
        pending_kind: str = "first"
        pending_switched: bool = False

        def flush_block(end_ts: int) -> None:
            nonlocal prev_block_end_us
            if cur_start_us is None or not cur_text:
                return
            gap = (cur_start_us - prev_block_end_us) if prev_block_end_us is not None else 0
            blocks.append(Block(
                start_ts_us=cur_start_us,
                end_ts_us=end_ts,
                app_bundle_id=cur_app or "",
                app_name=resolve_name(cur_app or ""),
                text="".join(cur_text),
                gap_since_prev_us=gap,
                gap_kind=pending_kind,
                triggered_by_app_switch=pending_switched,
            ))
            prev_block_end_us = end_ts

        for r in rows:
            ts  = r["ts_unix_us"]
            kc  = r["keycode"]
            ch  = r["characters"]
            mod = r["modifier_flags"] or 0
            app = r["app_bundle_id"] or ""

            # Skip Cmd/Ctrl shortcuts (they're app commands, not typing).
            if mod & (_MOD_CMD | _MOD_CTRL):
                continue
            # Backspace pops one character from the current buffer.
            if kc == 51:
                if cur_text:
                    last = cur_text[-1]
                    if len(last) <= 1:
                        cur_text.pop()
                    else:
                        cur_text[-1] = last[:-1]
                    last_event_ts = ts
                continue
            # Forward-delete: can't meaningfully render.
            if kc == 117:
                continue
            if not ch:
                continue
            cp = ord(ch[0])
            if cp < 32 and ch not in ("\n", "\r", "\t"):
                continue
            if cp == 127:
                continue

            gap = ts - last_event_ts if last_event_ts is not None else 0
            app_switched = (cur_app is not None and app != cur_app)

            # First event of the day — initialize, no transition.
            if cur_app is None:
                cur_app = app
                cur_start_us = ts
                cur_text.append(ch)
                last_event_ts = ts
                continue

            # Decide whether this event starts a new block.
            transition: str | None = None
            if gap > SECTION_US:
                transition = "session"
            elif gap > PAUSE_US:
                transition = "section"
            elif gap > PARAGRAPH_US:
                transition = "pause"
            elif app_switched:
                transition = "app-switch"

            if transition is not None:
                # Close current block, then promote the transition to be
                # the gap_kind of the *next* block (about to be built).
                flush_block(last_event_ts or ts)
                cur_text = []
                cur_app = app
                cur_start_us = ts
                pending_kind = transition
                pending_switched = app_switched
            elif gap > INLINE_US:
                # Within-block paragraph break.
                cur_text.append("\n\n")

            cur_text.append(ch)
            last_event_ts = ts

        # Final block.
        flush_block(last_event_ts or 0)
        return blocks
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _fmt_gap_us(us: int) -> str:
    s = us // 1_000_000
    if s < 60:
        return f"{s}s"
    if s < 3_600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86_400:
        return f"{s // 3_600}h{(s % 3_600) // 60:02d}m"
    return f"{s // 86_400}d"


def _render_block_txt(b: Block) -> str:
    start_dt = datetime.fromtimestamp(b.start_ts_us / 1_000_000)
    parts: list[str] = [start_dt.strftime("%H:%M")]
    if b.gap_kind == "pause":
        parts.append(f"⏸ {_fmt_gap_us(b.gap_since_prev_us)}")
    elif b.gap_kind == "section":
        parts.append(f"⏸ {_fmt_gap_us(b.gap_since_prev_us)} section")
    elif b.gap_kind == "session":
        parts.append(f"⏸ {_fmt_gap_us(b.gap_since_prev_us)} session")
    # Always show the app for block boundaries.
    if b.app_name:
        prefix = "→ " if b.triggered_by_app_switch else ""
        parts.append(f"{prefix}{b.app_name}")
    header = "[" + " · ".join(parts) + "]"
    return f"{header}\n{b.text}\n"


def render_day_txt(date_str: str, thresholds: dict[str, int] | None = None) -> str:
    """Render an entire day's corpus as a single plain-text document."""
    blocks = segment_blocks(date_str, thresholds)
    try:
        weekday = datetime.fromisoformat(date_str).strftime("%A")
    except ValueError:
        weekday = ""
    header = f"=== {date_str}" + (f" · {weekday}" if weekday else "") + " ===\n\n"
    if not blocks:
        return header + "(no typing captured)\n"
    body = "\n".join(_render_block_txt(b) for b in blocks)
    return header + body


def extract_to_file(date_str: str, thresholds: dict[str, int] | None = None) -> Path:
    """Write a day's corpus to data/corpus/YYYY-MM-DD.txt and return the path."""
    corpus_dir = STATE_DIR / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    out_path = corpus_dir / f"{date_str}.txt"
    out_path.write_text(render_day_txt(date_str, thresholds), encoding="utf-8")
    return out_path


def query_day_raw_text(date_str: str, gap_threshold_ms: int = 30_000) -> str:
    """Return one continuous string of everything typed on a given local-time
    day, with backspace replay, shortcut/control-char filtering, and light
    structural annotations:

      • `[App Name]` markers inserted whenever the foreground app changes.
        Inline (text follows on same line). Re-issued after every divider.
      • `------` dividers inserted whenever the gap since the previous typed
        keystroke is >= gap_threshold_ms milliseconds. Wrapped in blank
        lines (2 before + 2 after).

    Backspaces only pop user-typed characters — never the structural
    markers we insert.
    """
    conn = _ro_connect()
    if conn is None:
        return ""
    try:
        resolve_name = _app_name_resolver(conn)
        start_us, end_us = _local_day_bounds_us(date_str)
        rows = conn.execute(
            """
            SELECT keycode, characters, modifier_flags, app_bundle_id, ts_unix_us
            FROM events
            WHERE event_type = 10
              AND ts_unix_us >= ? AND ts_unix_us < ?
            ORDER BY ts_unix_us ASC
            """,
            (start_us, end_us),
        ).fetchall()

        gap_threshold_us = max(0, gap_threshold_ms) * 1_000

        # Segments are tagged so backspace can find the last *typed* run and
        # leave structural markers untouched. Kind is 'typed' or 'marker'.
        segments: list[list[str]] = []   # each entry is [kind, text]

        def push_typed(ch: str) -> None:
            # Append to the most-recent typed segment if it's still on top,
            # otherwise start a fresh one.
            if segments and segments[-1][0] == "typed":
                segments[-1][1] += ch
            else:
                segments.append(["typed", ch])

        def push_marker(text: str) -> None:
            segments.append(["marker", text])

        def backspace() -> None:
            # Walk backwards, find the last typed segment, pop one char.
            for i in range(len(segments) - 1, -1, -1):
                if segments[i][0] == "typed":
                    s = segments[i][1]
                    if len(s) <= 1:
                        segments.pop(i)
                    else:
                        segments[i][1] = s[:-1]
                    return

        def name_for(bid: str) -> str:
            return resolve_name(bid) or bid or "(unknown)"

        current_app: str | None = None
        last_typed_ts: int | None = None

        for r in rows:
            mod = r["modifier_flags"] or 0
            kc  = r["keycode"]
            ch  = r["characters"]
            app = r["app_bundle_id"] or ""
            ts  = r["ts_unix_us"]

            if mod & (_MOD_CMD | _MOD_CTRL):
                continue
            if kc == 51:  # backspace
                backspace()
                continue
            if kc == 117:  # forward-delete
                continue
            if not ch:
                continue
            cp = ord(ch[0])
            if cp < 32 and ch not in ("\n", "\r", "\t"):
                continue
            if cp == 127:
                continue

            # Real typed char. Decide which markers we owe before it.
            is_first    = current_app is None
            app_changed = (current_app is not None) and (app != current_app)
            gap = (ts - last_typed_ts) if last_typed_ts is not None else 0
            wide_gap = (last_typed_ts is not None) and (gap >= gap_threshold_us)

            if is_first:
                push_marker(f"[{name_for(app)}] ")
            elif wide_gap:
                # 3 newlines on each side gives 2 blank lines visually,
                # bracketing the dashes.
                push_marker("\n\n\n------\n\n\n")
                push_marker(f"[{name_for(app)}] ")
            elif app_changed:
                push_marker(f"\n[{name_for(app)}] ")
            # else: same app, gap < threshold → just continue typing inline.

            push_typed(ch)
            current_app   = app
            last_typed_ts = ts

        # ---- cleanup pass: collapse / strip orphan markers --------------
        #
        # Orphan situations to fix:
        #   (a) user backspaced all typed content → marker stranded.
        #   (b) user typed only whitespace (e.g. \r from a Citrix Enter
        #       press) → marker followed by visually-empty content, looks
        #       indistinguishable from (a).
        #
        # A typed segment is "substantive" iff it contains at least one
        # non-whitespace character. Marker runs whose following typed
        # segment is non-substantive are treated as orphans and dropped.
        # Within a kept marker run, only the LAST divider + LAST app
        # marker survive — earlier ones reference app switches whose
        # content never materialized.
        out: list[str] = []
        i = 0
        n = len(segments)
        while i < n:
            if segments[i][0] == "typed":
                # Substantive → emit. Whitespace-only → drop quietly (it's
                # the empty section between two marker runs).
                if segments[i][1].strip() != "":
                    out.append(segments[i][1])
                i += 1
                continue
            # Marker run.
            j = i
            while j < n and segments[j][0] == "marker":
                j += 1
            # has_subst is True iff a substantive typed segment follows.
            has_subst = (j < n and segments[j][1].strip() != "")
            if has_subst:
                last_divider: str | None = None
                last_app:     str | None = None
                for k in range(i, j):
                    txt = segments[k][1]
                    if "------" in txt:
                        last_divider = txt
                    else:
                        last_app = txt
                if last_divider is not None:
                    out.append(last_divider)
                    if last_app is not None:
                        # Divider already supplies trailing newlines; strip
                        # any leading newline the app marker carried from
                        # the inline-app-switch form.
                        out.append(last_app.lstrip("\n"))
                elif last_app is not None:
                    out.append(last_app)
            # else: orphan run, drop entirely.
            i = j

        # Document shouldn't start with a blank line if the surviving first
        # element happened to be an inline-app-switch marker with \n prefix.
        return "".join(out).lstrip("\n")
    except sqlite3.Error:
        return ""
    finally:
        conn.close()


def all_corpus_dates() -> list[str]:
    """All distinct local-time dates that have any keyDown events."""
    conn = _ro_connect()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT DISTINCT date(ts_unix_us / 1000000, 'unixepoch', 'localtime') AS d
            FROM events
            WHERE event_type = 10
            ORDER BY d DESC
            """
        ).fetchall()
        return [r["d"] for r in rows if r["d"]]
    finally:
        conn.close()


def query_char_histogram(limit: int = 30) -> list[dict[str, Any]]:
    """Most-pressed characters (keyDown events with a unicode payload)."""
    conn = _ro_connect()
    if conn is None:
        return []
    try:
        rows = conn.execute(
            """
            SELECT characters, COUNT(*) AS cnt
            FROM events
            WHERE event_type = 10
              AND characters IS NOT NULL
              AND length(characters) > 0
            GROUP BY characters
            ORDER BY cnt DESC
            LIMIT ?
            """,
            (max(1, min(limit, 200)),),
        ).fetchall()
        return [{"char": r["characters"], "count": r["cnt"]} for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


# -----------------------------------------------------------------------------
#  HTTP handler
# -----------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    # Silence the default per-request log line; we'll log only the interesting bits.
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003 (override)
        return

    # ------- helpers ------------------------------------------------------

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # Belt-and-suspenders: bind to localhost AND set CORS to deny.
        self.send_header("Access-Control-Allow-Origin", "null")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, obj: dict[str, Any]) -> None:
        self._send(code, json.dumps(obj).encode("utf-8"), "application/json")

    # ------- routes -------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (http.server convention)
        parsed = urlparse(self.path)
        path   = parsed.path
        qs     = parse_qs(parsed.query)

        # SPA routes: serve the same HTML for /, /live, /analytics, /corpus
        # so deep-linking + browser refresh on a subroute Just Works. The
        # client-side router picks up window.location.pathname and renders
        # the matching view.
        if path in ("/", "/index.html", "/live", "/analytics", "/corpus"):
            self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/favicon.ico":
            self._send(200, FAVICON_SVG.encode("utf-8"), "image/svg+xml")
            return
        if path == "/healthz":
            self._send_json(200, {"ok": True})
            return

        # ------- read-only views over the events DB --------------------
        if path == "/events":
            try:
                limit = int(qs.get("limit", ["50"])[0])
            except ValueError:
                limit = 50
            include_all = qs.get("all", ["0"])[0] == "1"
            events = query_events(limit=limit, key_down_only=not include_all)
            self._send_json(200, {"ok": True, "events": events})
            return

        if path == "/apps":
            try:
                limit = int(qs.get("limit", ["10"])[0])
            except ValueError:
                limit = 10
            apps = query_app_summary(limit=limit)
            self._send_json(200, {"ok": True, "apps": apps})
            return

        if path == "/totals":
            self._send_json(200, {"ok": True, "totals": query_totals()})
            return

        if path == "/hour-histogram":
            self._send_json(200, {"ok": True, "hours": query_hour_histogram()})
            return

        if path == "/char-histogram":
            try:
                limit = int(qs.get("limit", ["30"])[0])
            except ValueError:
                limit = 30
            self._send_json(200, {"ok": True, "chars": query_char_histogram(limit)})
            return

        if path == "/wpm":
            try:
                window = int(qs.get("window", ["10"])[0])
            except ValueError:
                window = 10
            window = max(1, min(window, 600))
            self._send_json(200, {"ok": True, **query_wpm(window)})
            return

        if path == "/recent-text":
            try:
                limit = int(qs.get("limit", ["500"])[0])
            except ValueError:
                limit = 500
            self._send_json(200, {"ok": True, "text": query_recent_text(limit)})
            return

        if path == "/blocks":
            date_str = qs.get("date", [None])[0] or DateT.today().isoformat()
            th = dict(DEFAULT_THRESHOLDS)
            for key in ("inline_ms", "paragraph_ms", "pause_ms", "section_ms"):
                if key in qs:
                    try:
                        th[key] = max(0, int(qs[key][0]))
                    except ValueError:
                        pass
            blocks = [asdict(b) for b in segment_blocks(date_str, th)]
            self._send_json(200, {
                "ok": True,
                "date": date_str,
                "thresholds_ms": {k: v for k, v in th.items()},
                "blocks": blocks,
            })
            return

        if path == "/corpus-dates":
            self._send_json(200, {"ok": True, "dates": all_corpus_dates()})
            return

        if path == "/raw-text":
            date_str = qs.get("date", [None])[0] or DateT.today().isoformat()
            try:
                gap_ms = int(qs.get("gap_ms", ["15000"])[0])
            except ValueError:
                gap_ms = 15_000
            text = query_day_raw_text(date_str, gap_threshold_ms=gap_ms)
            self._send_json(200, {"ok": True, "date": date_str, "text": text})
            return

        self._send(404, b"not found\n", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/api":
            self._send(404, b"not found\n", "text/plain")
            return

        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_REQ_BYTES:
            self._send_json(400, {"ok": False, "error": "invalid content-length"})
            return

        try:
            raw = self.rfile.read(length)
            req = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            self._send_json(400, {"ok": False, "error": f"bad json: {e}"})
            return

        if not isinstance(req, dict) or "op" not in req:
            self._send_json(400, {"ok": False, "error": "missing op"})
            return

        try:
            resp = call_logger(req)
        except DaemonOfflineError as e:
            self._send_json(200, {"ok": False, "daemon_offline": True, "error": str(e)})
            return
        except Exception as e:  # noqa: BLE001 — surface unexpected errors to the UI
            self._send_json(500, {"ok": False, "error": f"proxy error: {e}"})
            return

        self._send_json(200, resp)


# -----------------------------------------------------------------------------
#  Embedded UI — single self-contained HTML doc with client-side routing
#  (Home / Live / Analytics).
# -----------------------------------------------------------------------------

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>keylogarithm</title>
<link rel="icon" href="/favicon.ico" type="image/svg+xml">
<style>
  :root {
    --bg:         #0c0d10;
    --panel:      #14161b;
    --panel-2:    #1a1d24;
    --border:     #262a33;
    --text:       #e6e7ea;
    --text-dim:   #8b909c;
    --text-faint: #5b6070;
    --accent:     #f4a261;   /* fox amber */
    --accent-2:   #e76f51;
    --good:       #7bc97f;
    --warn:       #f0b95a;
    --bad:        #e06868;
    --mono:       ui-monospace, "SF Mono", "Menlo", "Cascadia Mono", monospace;
  }

  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", sans-serif;
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }
  .wrap {
    max-width: 880px;
    margin: 28px auto;
    padding: 0 24px 80px;
  }

  /* ─── Top nav ────────────────────────────────────────────────── */
  header {
    display: flex;
    align-items: center;
    gap: 14px;
    margin-bottom: 14px;
  }
  header .sigil { font-size: 20px; }
  header .brand {
    font-size: 16px;
    font-weight: 600;
    letter-spacing: -0.01em;
  }
  header nav.route-nav {
    display: flex;
    gap: 4px;
    flex: 1;
    margin-left: 10px;
  }
  header nav.route-nav a {
    color: var(--text-dim);
    text-decoration: none;
    padding: 6px 14px;
    border-radius: 8px;
    font-size: 13px;
    font-weight: 500;
    transition: background .15s, color .15s;
  }
  header nav.route-nav a:hover {
    background: var(--panel);
    color: var(--text);
  }
  header nav.route-nav a.active {
    background: var(--accent);
    color: #1a1208;
  }
  header .ver {
    color: var(--text-faint);
    font-family: var(--mono);
    font-size: 11px;
  }

  /* ─── Persistent state strip ─────────────────────────────────── */
  .state-strip {
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 14px 20px;
    margin-bottom: 20px;
  }
  .dot {
    width: 12px; height: 12px;
    border-radius: 50%;
    background: var(--text-faint);
    flex-shrink: 0;
    transition: background .2s, box-shadow .2s;
  }
  .dot.running { background: var(--good); box-shadow: 0 0 12px var(--good); }
  .dot.paused  { background: var(--warn); }
  .dot.offline { background: var(--bad); }
  .state-text { flex: 1; min-width: 0; }
  .state-label { font-size: 15px; font-weight: 600; }
  .state-sub { font-size: 11px; color: var(--text-dim); margin-top: 1px; }
  .state-app {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-dim);
    max-width: 260px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }

  /* ─── Panels ─────────────────────────────────────────────────── */
  .panel {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 18px 20px;
    margin-bottom: 12px;
  }
  .panel h2 {
    margin: 0 0 12px;
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--text-dim);
    font-weight: 600;
  }
  .panel-head {
    display: flex;
    align-items: center;
    gap: 12px;
    margin-bottom: 12px;
  }
  .panel-head h2 { margin: 0; flex: 1; }
  .panel-head .view-more {
    font-size: 11px;
    color: var(--accent);
    text-decoration: none;
    text-transform: uppercase;
    letter-spacing: 0.08em;
  }
  .panel-head .view-more:hover { color: var(--accent-2); }

  /* ─── Buttons ────────────────────────────────────────────────── */
  button {
    appearance: none;
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 7px 14px;
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    font-family: inherit;
    transition: background .15s, border-color .15s;
  }
  button:hover:not(:disabled) {
    background: #20242c;
    border-color: #353a45;
  }
  button.primary {
    background: var(--accent);
    color: #1a1208;
    border-color: var(--accent);
  }
  button.primary:hover:not(:disabled) {
    background: #f7b378;
    border-color: #f7b378;
  }
  button.danger {
    background: transparent;
    color: var(--accent-2);
    border-color: #422c36;
  }
  button.danger:hover:not(:disabled) {
    background: rgba(231, 111, 81, 0.12);
  }
  button:disabled { opacity: .4; cursor: not-allowed; }

  /* ─── Inputs ─────────────────────────────────────────────────── */
  .filter-input {
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 8px 14px;
    font-size: 13px;
    font-family: inherit;
    width: 100%;
    margin-bottom: 12px;
  }
  .filter-input::placeholder { color: var(--text-faint); }
  .filter-input:focus { outline: none; border-color: var(--accent); }

  /* ─── Metrics grid ───────────────────────────────────────────── */
  .metrics {
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 10px;
    margin-bottom: 12px;
  }
  .metrics.four { grid-template-columns: repeat(4, 1fr); }
  .metric {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
  }
  .metric .label {
    color: var(--text-dim);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.08em;
  }
  .metric .value {
    font-family: var(--mono);
    font-size: 22px;
    font-weight: 500;
    margin-top: 4px;
    letter-spacing: -0.02em;
  }
  .metric .value.small { font-size: 17px; }
  .metric .sub {
    color: var(--text-faint);
    font-size: 11px;
    margin-top: 2px;
    font-family: var(--mono);
  }
  .metric.wpm-gauge .value {
    font-size: 40px;
    color: var(--accent);
    line-height: 1.1;
  }

  /* ─── Health rows ────────────────────────────────────────────── */
  .health-row {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 7px 0;
    border-bottom: 1px solid var(--border);
    font-size: 13px;
  }
  .health-row:last-child { border-bottom: none; }
  .health-row .name { flex: 1; }
  .health-row .val  {
    font-family: var(--mono);
    color: var(--text-dim);
    font-size: 12px;
  }
  .check { width: 14px; text-align: center; }
  .check.ok   { color: var(--good); }
  .check.warn { color: var(--warn); }
  .check.bad  { color: var(--bad);  }
  .check.unk  { color: var(--text-faint); }

  /* ─── Events tail (shared) ──────────────────────────────────── */
  .events {
    font-family: var(--mono);
    font-size: 12px;
    max-height: 360px;
    overflow-y: auto;
  }
  .events.tall { max-height: 480px; }
  .event-row {
    display: grid;
    grid-template-columns: 60px 64px 1fr 1fr;
    gap: 10px;
    padding: 4px 0;
    border-bottom: 1px solid var(--border);
    align-items: center;
  }
  .event-row:last-child { border-bottom: none; }
  .event-row .e-time { color: var(--text-faint); }
  .event-row .e-mods { color: var(--accent); letter-spacing: 0.05em; }
  .event-row .e-char {
    color: var(--text);
    white-space: pre;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .event-row .e-char.special { color: var(--text-dim); font-style: italic; }
  .event-row .e-app {
    color: var(--text-dim);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .events-empty {
    color: var(--text-faint);
    font-size: 13px;
    padding: 12px 0;
    font-family: -apple-system, sans-serif;
  }

  /* ─── Typed-text panel (the cute one) ────────────────────────── */
  .typed-text {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", sans-serif;
    font-size: 14px;
    line-height: 1.7;
    color: var(--text);
    white-space: pre-wrap;
    word-break: break-word;
    max-height: 220px;
    overflow-y: auto;
    padding: 14px 16px;
    background: var(--panel-2);
    border-radius: 8px;
    border: 1px solid var(--border);
  }
  .typed-text-empty { color: var(--text-faint); font-style: italic; }
  .typed-text .cursor {
    display: inline-block;
    width: 6px;
    height: 16px;
    vertical-align: text-bottom;
    background: var(--accent);
    margin-left: 2px;
    animation: blink 1.1s steps(2) infinite;
  }
  @keyframes blink {
    0%   { opacity: 1; }
    50%  { opacity: 0.15; }
    100% { opacity: 1; }
  }

  /* ─── Live view controls ─────────────────────────────────────── */
  .live-controls {
    display: flex;
    align-items: center;
    gap: 16px;
    flex-wrap: wrap;
  }
  .live-controls label {
    font-size: 12px;
    color: var(--text-dim);
    display: flex;
    align-items: center;
    gap: 6px;
    cursor: pointer;
    user-select: none;
  }

  /* ─── Apps bars ──────────────────────────────────────────────── */
  .apps { display: grid; gap: 6px; }
  .app-row {
    display: grid;
    grid-template-columns: 1fr 90px;
    gap: 12px;
    align-items: center;
  }
  .bar-wrap {
    position: relative;
    height: 24px;
    border-radius: 4px;
    background: var(--panel-2);
    overflow: hidden;
  }
  .bar {
    position: absolute;
    top: 0; bottom: 0; left: 0;
    background: rgba(244, 162, 97, 0.22);
  }
  .app-row .name {
    position: relative;
    padding: 0 12px;
    line-height: 24px;
    font-size: 13px;
    z-index: 1;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .app-row .count {
    font-family: var(--mono);
    color: var(--text-dim);
    font-size: 12px;
    text-align: right;
  }

  /* ─── Hour histogram ─────────────────────────────────────────── */
  .hour-hist {
    display: grid;
    grid-template-columns: repeat(24, 1fr);
    gap: 2px;
    align-items: end;
    height: 160px;
    padding: 0 0 4px;
  }
  .hour-bar {
    background: rgba(244, 162, 97, 0.3);
    border-radius: 2px 2px 0 0;
    min-height: 2px;
    position: relative;
    transition: background .2s;
  }
  .hour-bar:hover { background: rgba(244, 162, 97, 0.6); }
  .hour-bar::after {
    content: attr(data-count);
    position: absolute;
    bottom: 100%;
    left: 50%;
    transform: translateX(-50%);
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 4px 8px;
    font-size: 11px;
    font-family: var(--mono);
    color: var(--text);
    opacity: 0;
    pointer-events: none;
    white-space: nowrap;
    margin-bottom: 4px;
    transition: opacity .15s;
  }
  .hour-bar:hover::after { opacity: 1; }
  .hour-labels {
    display: grid;
    grid-template-columns: repeat(24, 1fr);
    gap: 2px;
    margin-top: 6px;
  }
  .hour-label {
    font-size: 10px;
    color: var(--text-faint);
    text-align: center;
    font-family: var(--mono);
  }

  /* ─── Char histogram ─────────────────────────────────────────── */
  .char-hist {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(86px, 1fr));
    gap: 6px;
  }
  .char-tile {
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px 8px 10px;
    text-align: center;
    position: relative;
    overflow: hidden;
  }
  .char-tile .ch-fill {
    position: absolute;
    bottom: 0; left: 0; right: 0;
    background: rgba(244, 162, 97, 0.16);
  }
  .char-tile .ch-glyph {
    font-family: var(--mono);
    font-size: 18px;
    font-weight: 500;
    color: var(--text);
    position: relative;
  }
  .char-tile .ch-glyph.special {
    color: var(--text-dim);
    font-size: 13px;
    font-style: italic;
  }
  .char-tile .ch-count {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-dim);
    margin-top: 2px;
    position: relative;
  }

  /* ─── Corpus view ────────────────────────────────────────────── */
  .corpus-controls {
    position: sticky;
    top: 0;
    z-index: 10;
    background: var(--panel);
    backdrop-filter: blur(8px);
  }
  .corpus-controls-row {
    display: flex;
    align-items: center;
    gap: 18px;
    flex-wrap: wrap;
  }
  .corpus-controls label {
    display: flex;
    flex-direction: column;
    gap: 4px;
    font-size: 11px;
    color: var(--text-dim);
    text-transform: uppercase;
    letter-spacing: 0.08em;
  }
  .corpus-controls input[type="date"],
  .corpus-controls select {
    background: var(--panel-2);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 10px;
    font-size: 13px;
    font-family: inherit;
    color-scheme: dark;
    cursor: pointer;
  }
  .corpus-controls select:hover,
  .corpus-controls input[type="date"]:hover { border-color: #353a45; }
  .corpus-controls select:disabled {
    opacity: 0.4;
    cursor: not-allowed;
  }
  .corpus-mode-toggle {
    flex-direction: row !important;
    align-items: center;
    gap: 8px !important;
    cursor: pointer;
    padding: 6px 12px;
    background: var(--panel-2);
    border: 1px solid var(--border);
    border-radius: 6px;
    text-transform: none !important;
    letter-spacing: 0 !important;
    font-size: 12px !important;
    color: var(--text) !important;
  }
  .corpus-mode-toggle:has(input:checked) {
    background: rgba(244, 162, 97, 0.15);
    border-color: var(--accent);
    color: var(--accent) !important;
  }
  .corpus-mode-toggle input { accent-color: var(--accent); }
  .corpus-controls button {
    margin-left: auto;
    padding: 6px 14px;
    font-size: 12px;
  }
  .corpus-raw {
    margin-top: 16px;
    padding: 18px 22px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter", sans-serif;
    font-size: 14px;
    line-height: 1.75;
    color: var(--text);
    white-space: pre-wrap;
    word-break: break-word;
  }
  .corpus-summary {
    margin-top: 10px;
    font-size: 12px;
    color: var(--text-faint);
    font-family: var(--mono);
  }
  .corpus-blocks {
    margin-top: 16px;
  }
  .corpus-block {
    margin-bottom: 18px;
    padding: 14px 18px;
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
  }
  .corpus-block.session {
    border-top: 2px solid var(--accent);
  }
  .corpus-block.section {
    border-left: 2px solid var(--accent);
  }
  .corpus-block-header {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-dim);
    margin-bottom: 8px;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  .corpus-block-header .time {
    color: var(--text);
    font-weight: 500;
  }
  .corpus-block-header .pause {
    color: var(--accent);
  }
  .corpus-block-header .app {
    color: var(--text-dim);
  }
  .corpus-block-header .arrow {
    color: var(--accent-2);
  }
  .corpus-block-text {
    font-size: 14px;
    line-height: 1.7;
    color: var(--text);
    white-space: pre-wrap;
    word-break: break-word;
  }
  .corpus-empty {
    color: var(--text-faint);
    padding: 24px 0;
    text-align: center;
    font-style: italic;
  }

  /* ─── Footer ─────────────────────────────────────────────────── */
  footer {
    color: var(--text-faint);
    font-size: 11px;
    font-family: var(--mono);
    margin-top: 28px;
    line-height: 1.8;
  }
  footer .path { color: var(--text-dim); }

  /* ─── Toast ──────────────────────────────────────────────────── */
  #toast {
    position: fixed;
    bottom: 24px; left: 50%;
    transform: translateX(-50%) translateY(20px);
    background: #23262e;
    color: var(--text);
    border: 1px solid var(--border);
    padding: 10px 16px;
    border-radius: 8px;
    font-size: 13px;
    opacity: 0;
    transition: opacity .2s, transform .2s;
    pointer-events: none;
    z-index: 100;
  }
  #toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  #toast.bad { border-color: #5a3030; }

  /* ─── View visibility (router-managed) ───────────────────────── */
  .view[hidden] { display: none !important; }
</style>
</head>
<body>
<div class="wrap">

  <header>
    <span class="sigil">🦊</span>
    <span class="brand">keylogarithm</span>
    <nav class="route-nav">
      <a href="/" data-route="home" id="nav-home">Home</a>
      <a href="/live" data-route="live" id="nav-live">Live</a>
      <a href="/corpus" data-route="corpus" id="nav-corpus">Corpus</a>
      <a href="/analytics" data-route="analytics" id="nav-analytics">Analytics</a>
    </nav>
    <span class="ver" id="ver">v…</span>
  </header>

  <!-- Persistent state strip (always visible regardless of view) -->
  <div class="state-strip panel">
    <span class="dot" id="dot"></span>
    <div class="state-text">
      <div class="state-label" id="state-label">connecting…</div>
      <div class="state-sub" id="state-sub"></div>
    </div>
    <span class="state-app" id="state-app" title=""></span>
    <button class="primary" id="btn-toggle">…</button>
  </div>

  <main>

    <!-- ─────────── HOME ─────────── -->
    <section id="view-home" class="view">
      <div class="metrics">
        <div class="metric">
          <div class="label">Events written</div>
          <div class="value" id="m-events">—</div>
          <div class="sub" id="m-events-sub">since start: —</div>
        </div>
        <div class="metric">
          <div class="label">Uptime</div>
          <div class="value" id="m-uptime">—</div>
          <div class="sub" id="m-uptime-sub">started: —</div>
        </div>
        <div class="metric">
          <div class="label">Database</div>
          <div class="value" id="m-db">—</div>
          <div class="sub" id="m-db-sub">last flush: —</div>
        </div>
      </div>

      <div class="panel">
        <h2>Health</h2>
        <div id="health"></div>
      </div>

      <div class="panel">
        <div class="panel-head">
          <h2>Top apps</h2>
          <a href="/analytics" data-route="analytics" class="view-more">view analytics →</a>
        </div>
        <div class="apps" id="home-apps"></div>
      </div>
    </section>

    <!-- ─────────── LIVE ─────────── -->
    <section id="view-live" class="view" hidden>
      <div class="metrics">
        <div class="metric wpm-gauge">
          <div class="label">Live WPM (10s window)</div>
          <div class="value" id="live-wpm">—</div>
          <div class="sub" id="live-wpm-sub">chars: 0</div>
        </div>
        <div class="metric">
          <div class="label">Events/sec</div>
          <div class="value" id="live-rate">—</div>
          <div class="sub">rolling between polls</div>
        </div>
        <div class="metric">
          <div class="label">Showing</div>
          <div class="value small" id="live-showing">0</div>
          <div class="sub" id="live-showing-sub">of last 200</div>
        </div>
      </div>

      <div class="panel">
        <h2>What you just typed</h2>
        <div class="typed-text" id="typed-text">
          <span class="typed-text-empty">Type something — the rolling text window will appear here as you write.</span>
        </div>
      </div>

      <div class="panel">
        <div class="live-controls" style="margin-bottom: 12px">
          <label><input type="checkbox" id="live-all"> show keyUp + flagsChanged</label>
          <label><input type="checkbox" id="live-pause"> pause feed</label>
        </div>
        <input id="live-filter" type="text" placeholder="filter by app (e.g. apple.Terminal)" class="filter-input">
        <div class="events tall" id="live-events"></div>
      </div>
    </section>

    <!-- ─────────── CORPUS ─────────── -->
    <section id="view-corpus" class="view" hidden>
      <div class="panel corpus-controls">
        <div class="corpus-controls-row">
          <label class="corpus-field">
            <span>Date</span>
            <input type="date" id="corpus-date">
          </label>
          <label class="corpus-field corpus-inline-field">
            <span>Inline gap</span>
            <select id="corpus-inline">
              <option value="1000">1 second</option>
              <option value="3000">3 seconds</option>
              <option value="6000" selected>6 seconds</option>
              <option value="10000">10 seconds</option>
              <option value="15000">15 seconds</option>
              <option value="30000">30 seconds</option>
              <option value="60000">1 minute</option>
              <option value="120000">2 minutes</option>
            </select>
          </label>
          <label class="corpus-field corpus-block-field">
            <span>Block break</span>
            <select id="corpus-block">
              <option value="15000">15 seconds</option>
              <option value="30000" selected>30 seconds</option>
              <option value="60000">1 minute</option>
              <option value="120000">2 minutes</option>
              <option value="300000">5 minutes</option>
              <option value="900000">15 minutes</option>
              <option value="3600000">1 hour</option>
              <option value="7200000">2 hours</option>
              <option value="86400000">never (one block per app)</option>
            </select>
          </label>
          <label class="corpus-field corpus-rawgap-field">
            <span>Section break (raw)</span>
            <select id="corpus-rawgap">
              <option value="10000">10 seconds</option>
              <option value="15000">15 seconds</option>
              <option value="30000" selected>30 seconds</option>
              <option value="60000">1 minute</option>
              <option value="120000">2 minutes</option>
              <option value="300000">5 minutes</option>
              <option value="900000">15 minutes</option>
            </select>
          </label>
          <label class="corpus-mode-toggle">
            <input type="checkbox" id="corpus-raw-toggle">
            <span>Raw mode</span>
          </label>
          <button id="corpus-refresh">Refresh</button>
        </div>
        <div class="corpus-summary" id="corpus-summary"></div>
      </div>

      <div id="corpus-blocks" class="corpus-blocks"></div>
      <div id="corpus-raw-text" class="corpus-raw" hidden></div>
    </section>

    <!-- ─────────── ANALYTICS ─────────── -->
    <section id="view-analytics" class="view" hidden>
      <div class="metrics four">
        <div class="metric">
          <div class="label">Total events</div>
          <div class="value" id="a-total">—</div>
        </div>
        <div class="metric">
          <div class="label">Key presses</div>
          <div class="value" id="a-keydowns">—</div>
        </div>
        <div class="metric">
          <div class="label">Distinct apps</div>
          <div class="value" id="a-apps">—</div>
        </div>
        <div class="metric">
          <div class="label">Time span</div>
          <div class="value small" id="a-span">—</div>
        </div>
      </div>

      <div class="panel">
        <h2>Top apps (all time)</h2>
        <div class="apps" id="a-apps-list"></div>
      </div>

      <div class="panel">
        <h2>Activity by hour of day</h2>
        <div class="hour-hist" id="a-hour-hist"></div>
        <div class="hour-labels" id="a-hour-labels"></div>
      </div>

      <div class="panel">
        <h2>Most-pressed keys</h2>
        <div class="char-hist" id="a-char-hist"></div>
      </div>

      <div class="panel">
        <h2 style="margin-bottom: 6px">Coming soon: qwopus insights ✨</h2>
        <div style="color: var(--text-dim); font-size: 13px; line-height: 1.7">
          Future qwaxaude analyses over your corpus: typing-mood detection, app-by-app voice profiles,
          session boundaries, the typing-rhythm fingerprint, personal-best summaries.
        </div>
      </div>
    </section>

  </main>

  <footer>
    <div>config: <span class="path">&lt;project&gt;/data/config.json</span></div>
    <div>db:     <span class="path" id="db-path">&lt;project&gt;/data/keylogger.db</span></div>
    <div>socket: <span class="path">&lt;project&gt;/data/logger.sock</span></div>
  </footer>

</div>

<div id="toast"></div>

<script>
(() => {
  const $ = (id) => document.getElementById(id);

  // ───── shared state ─────
  const ROUTES = ['home', 'live', 'corpus', 'analytics'];
  let activeRoute = 'home';
  let timer = null;
  let lastDaemonOk = null;
  let isRunning = false;
  let lastEventsTotal = null;
  let lastEventsAt = null;
  let showAllLive = false;
  let livePaused = false;
  let liveFilter = '';
  // Corpus view state
  let corpusDate = null;        // YYYY-MM-DD; null = default to today
  let corpusInlineMs = 6_000;
  let corpusBlockMs  = 30_000;
  let corpusLoading  = false;

  // Suppress the browser's default spacebar = page-down behavior, which is
  // surprising when the dashboard tab happens to have focus while you type.
  document.addEventListener('keydown', (e) => {
    if (e.key === ' ' && !e.target.matches('input, textarea, select, button')) {
      e.preventDefault();
    }
  });

  // ───── formatters ─────
  function fmtNum(n) {
    if (n == null) return '—';
    return Number(n).toLocaleString('en-US');
  }
  function fmtBytes(b) {
    if (b == null || b < 0) return '—';
    const u = ['B','KB','MB','GB','TB'];
    let i = 0;
    while (b >= 1024 && i < u.length - 1) { b /= 1024; i++; }
    return b.toFixed(b >= 100 ? 0 : 1) + ' ' + u[i];
  }
  function fmtDuration(secs) {
    if (secs == null || secs < 0) return '—';
    secs = Math.max(0, Math.floor(secs));
    const d = Math.floor(secs / 86400);
    const h = Math.floor((secs % 86400) / 3600);
    const m = Math.floor((secs % 3600) / 60);
    const s = secs % 60;
    if (d > 0) return d + 'd ' + h + 'h';
    if (h > 0) return h + 'h ' + m + 'm';
    if (m > 0) return m + 'm ' + s + 's';
    return s + 's';
  }
  function fmtIso(usec) {
    if (!usec) return '—';
    return new Date(usec / 1000).toLocaleTimeString();
  }
  function tildify(p) {
    if (!p) return p;
    return p.replace(/^\/Users\/[^/]+/, '~');
  }
  function fmtRelTime(usec) {
    if (!usec) return '—';
    const ageMs = Date.now() - (usec / 1000);
    if (ageMs < 0)        return 'soon';
    if (ageMs < 1500)     return 'now';
    if (ageMs < 60000)    return Math.floor(ageMs / 1000) + 's';
    if (ageMs < 3600000)  return Math.floor(ageMs / 60000) + 'm';
    return new Date(usec / 1000).toLocaleTimeString();
  }
  function escapeHtml(s) {
    if (s == null) return '';
    return String(s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  // ───── modifier + char decoding (CGEventFlags bitmasks) ─────
  const MOD_CAPS    = 0x00010000;
  const MOD_SHIFT   = 0x00020000;
  const MOD_CONTROL = 0x00040000;
  const MOD_OPTION  = 0x00080000;
  const MOD_COMMAND = 0x00100000;
  const MOD_FN      = 0x00800000;
  function decodeMods(flags) {
    if (flags == null) return '';
    let out = '';
    if (flags & MOD_CONTROL) out += '⌃';
    if (flags & MOD_OPTION)  out += '⌥';
    if (flags & MOD_SHIFT)   out += '⇧';
    if (flags & MOD_COMMAND) out += '⌘';
    if (flags & MOD_CAPS)    out += '⇪';
    if (flags & MOD_FN)      out += 'fn';
    return out;
  }
  const KEYCODE_NAMES = {
    36: '↵', 48: '⇥', 49: '␣', 51: '⌫', 53: '⎋', 117: 'fwd⌫',
    115: 'home', 119: 'end', 116: 'pgup', 121: 'pgdn',
    123: '←', 124: '→', 125: '↓', 126: '↑',
    122: 'F1', 120: 'F2', 99: 'F3', 118: 'F4', 96: 'F5',
    97: 'F6', 98: 'F7', 100: 'F8', 101: 'F9', 109: 'F10',
    103: 'F11', 111: 'F12',
  };
  function decodeChar(chars, keycode, type) {
    if (type === 12) return '(mod)';
    if (chars == null || chars === '') return KEYCODE_NAMES[keycode] || ('[kc ' + keycode + ']');
    if (chars === ' ')    return '␣';
    if (chars === '\n')   return '↵';
    if (chars === '\r')   return '↵';
    if (chars === '\t')   return '⇥';
    if (chars === '\x1b') return '⎋';
    if (chars === '\x7f') return '⌫';
    const cp = chars.charCodeAt(0);
    if (cp < 32) return '[c' + cp + ']';
    return chars;
  }
  function isSpecialChar(chars, type) {
    if (type === 12) return true;
    if (chars == null || chars === '') return true;
    const cp = chars.charCodeAt(0);
    return chars === ' ' || chars === '\n' || chars === '\r' ||
           chars === '\t' || cp < 32 || cp === 127;
  }
  function shortBundle(b) {
    if (!b) return '—';
    const parts = b.split('.');
    if (parts.length >= 2) return parts.slice(-2).join('.');
    return b;
  }

  function toast(msg, bad) {
    const t = $('toast');
    t.textContent = msg;
    t.classList.toggle('bad', !!bad);
    t.classList.add('show');
    clearTimeout(t._timer);
    t._timer = setTimeout(() => t.classList.remove('show'), 2200);
  }

  // ───── API (daemon socket via /api proxy) ─────
  async function api(op, extra) {
    const body = JSON.stringify(Object.assign({op}, extra || {}));
    try {
      const r = await fetch('/api', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body,
      });
      return await r.json();
    } catch (e) {
      return {ok: false, error: String(e)};
    }
  }

  // ───── routing ─────
  function pathToRoute(p) {
    if (p === '/live') return 'live';
    if (p === '/corpus') return 'corpus';
    if (p === '/analytics') return 'analytics';
    return 'home';
  }
  function routeToPath(r) { return r === 'home' ? '/' : '/' + r; }
  function navigate(route, push) {
    if (push === undefined) push = true;
    if (!ROUTES.includes(route)) route = 'home';
    if (push && window.location.pathname !== routeToPath(route)) {
      window.history.pushState({route}, '', routeToPath(route));
    }
    ROUTES.forEach(r => {
      $('view-' + r).hidden = r !== route;
      $('nav-' + r).classList.toggle('active', r === route);
    });
    activeRoute = route;
    schedulePolling();
  }
  document.addEventListener('click', (e) => {
    const link = e.target.closest('a[data-route]');
    if (!link) return;
    e.preventDefault();
    navigate(link.dataset.route);
  });
  window.addEventListener('popstate', () => {
    navigate(pathToRoute(window.location.pathname), false);
  });

  // ───── persistent state strip ─────
  function renderOffline(msg) {
    $('dot').className = 'dot offline';
    $('state-label').textContent = 'Daemon offline';
    $('state-sub').textContent = msg || 'no socket at ~/.plerooma/logger.sock';
    $('state-app').textContent = '';
    $('btn-toggle').disabled = true;
    if (lastDaemonOk !== false) toast('daemon offline', true);
    lastDaemonOk = false;
  }
  function renderStatusStrip(s) {
    if (lastDaemonOk === false) toast('daemon back online');
    lastDaemonOk = true;
    isRunning = !!s.running;
    $('dot').className = 'dot ' + (isRunning ? 'running' : 'paused');
    $('state-label').textContent = isRunning ? 'Logging' : 'Paused';
    $('state-sub').textContent = isRunning ? 'capturing every keystroke' : 'send Start when ready';
    $('btn-toggle').disabled = false;
    $('btn-toggle').textContent = isRunning ? 'Pause' : 'Start';
    $('btn-toggle').className = isRunning ? 'danger' : 'primary';
    const appName = s.current_app_name || '';
    const appBid  = s.current_app_bundle_id || '';
    const appText = appName ? (appName + ' · ' + appBid) : appBid;
    $('state-app').textContent = appText;
    $('state-app').title = appText;
  }
  $('btn-toggle').addEventListener('click', async () => {
    $('btn-toggle').disabled = true;
    const op = isRunning ? 'pause' : 'start';
    const r = await api(op);
    if (r.ok) toast(op === 'start' ? 'logging started' : 'logging paused');
    else      toast(op + ' failed: ' + (r.error || '?'), true);
    tick();
  });

  // ───── HOME view ─────
  function renderHomeMetrics(s) {
    $('m-events').textContent = fmtNum(s.events_written_total);
    let rateLine = 'since start: ' + fmtNum(s.events_written_since_start);
    if (lastEventsTotal != null && lastEventsAt != null && s.events_written_total >= lastEventsTotal) {
      const dt = (Date.now() - lastEventsAt) / 1000;
      if (dt > 0) {
        const rate = (s.events_written_total - lastEventsTotal) / dt;
        if (rate > 0) rateLine += ' · ' + rate.toFixed(1) + '/s';
      }
    }
    $('m-events-sub').textContent = rateLine;

    $('m-uptime').textContent = fmtDuration(s.uptime_seconds);
    $('m-uptime-sub').textContent = 'started: ' + fmtIso(s.started_at_us);

    $('m-db').textContent = fmtBytes(s.db_size_bytes);
    $('m-db-sub').textContent = 'last flush: ' + fmtIso(s.last_flush_ts_us);
    $('db-path').textContent = tildify(s.db_path) || '~/.plerooma/keylogger.db';
  }

  async function tickHome() {
    const r = await fetch('/apps?limit=5').then(r => r.json()).catch(() => null);
    if (r && r.apps) renderApps($('home-apps'), r.apps);
  }

  // ───── LIVE view ─────
  function updateLiveRate(s) {
    if (lastEventsTotal != null && lastEventsAt != null && s.events_written_total >= lastEventsTotal) {
      const dt = (Date.now() - lastEventsAt) / 1000;
      if (dt > 0) {
        const rate = (s.events_written_total - lastEventsTotal) / dt;
        $('live-rate').textContent = rate.toFixed(1);
      }
    }
  }

  async function tickLive() {
    if (livePaused) return;
    const evUrl = '/events?limit=200' + (showAllLive ? '&all=1' : '');
    const [eR, wR, tR] = await Promise.all([
      fetch(evUrl).then(r => r.json()).catch(() => null),
      fetch('/wpm?window=10').then(r => r.json()).catch(() => null),
      fetch('/recent-text?limit=500').then(r => r.json()).catch(() => null),
    ]);

    if (eR && eR.events) {
      let events = eR.events;
      if (liveFilter) {
        const f = liveFilter.toLowerCase();
        events = events.filter(e => (e.app || '').toLowerCase().includes(f));
      }
      renderEvents($('live-events'), events);
      $('live-showing').textContent = fmtNum(events.length);
      $('live-showing-sub').textContent = liveFilter ? 'matching "' + liveFilter + '"' : 'of last 200';
    }
    if (wR && wR.ok) {
      $('live-wpm').textContent = wR.wpm.toFixed(1);
      $('live-wpm-sub').textContent = 'chars: ' + fmtNum(wR.chars);
    }
    if (tR && tR.ok) {
      renderTypedText(tR.text || '');
    }
  }

  function renderTypedText(text) {
    const target = $('typed-text');
    if (!text || text.length === 0) {
      target.innerHTML = '<span class="typed-text-empty">Type something — the rolling text window will appear here as you write.</span>';
      return;
    }
    target.innerHTML = escapeHtml(text) + '<span class="cursor"></span>';
    target.scrollTop = target.scrollHeight;
  }

  $('live-all').addEventListener('change', (ev) => {
    showAllLive = ev.target.checked;
    tickLive();
  });
  $('live-pause').addEventListener('change', (ev) => {
    livePaused = ev.target.checked;
    if (!livePaused) tickLive();
  });
  $('live-filter').addEventListener('input', (ev) => {
    liveFilter = ev.target.value.trim();
    tickLive();
  });

  // ───── CORPUS view ─────
  function fmtCorpusGap(ms) {
    if (ms < 1000) return ms + 'ms';
    const s = Math.round(ms / 1000);
    if (s < 60) return s + 's';
    if (s < 3600) return Math.floor(s / 60) + 'm' + (s % 60).toString().padStart(2, '0') + 's';
    return Math.floor(s / 3600) + 'h' + Math.floor((s % 3600) / 60).toString().padStart(2, '0') + 'm';
  }

  function corpusAppName(b) {
    return b.app_name || b.app_bundle_id || '(unknown)';
  }

  function renderCorpusBlocks(date, blocks) {
    const target = $('corpus-blocks');
    if (!blocks || blocks.length === 0) {
      target.innerHTML = '<div class="corpus-empty">No typing captured on ' + escapeHtml(date) + '.</div>';
      return;
    }
    // Render newest blocks first (DESC). The backend returns chronological
    // order for segmentation correctness; we reverse just for display.
    const ordered = blocks.slice().reverse();
    target.innerHTML = ordered.map(b => {
      const dt = new Date(b.start_ts_us / 1000);
      const time = dt.toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
      const kindLabel = (b.gap_kind === 'session') ? ' session'
                      : (b.gap_kind === 'section') ? ' section'
                      : '';
      let header = '<span class="time">' + escapeHtml(time) + '</span>';
      if (b.gap_kind === 'pause' || b.gap_kind === 'section' || b.gap_kind === 'session') {
        header += ' <span class="pause">⏸ ' + escapeHtml(fmtCorpusGap(b.gap_since_prev_us / 1000)) + escapeHtml(kindLabel) + '</span>';
      }
      const arrowChar = b.triggered_by_app_switch ? '<span class="arrow">→</span> ' : '';
      header += ' <span class="app">' + arrowChar + escapeHtml(corpusAppName(b)) + '</span>';
      const cls = 'corpus-block' + (b.gap_kind === 'session' ? ' session' : b.gap_kind === 'section' ? ' section' : '');
      return '<div class="' + cls + '">'
           +   '<div class="corpus-block-header">' + header + '</div>'
           +   '<div class="corpus-block-text">' + escapeHtml(b.text) + '</div>'
           + '</div>';
    }).join('');
  }

  function renderCorpusSummary(date, blocks) {
    if (!blocks || blocks.length === 0) {
      $('corpus-summary').textContent = '';
      return;
    }
    const totalChars = blocks.reduce((s, b) => s + (b.text || '').length, 0);
    const firstBlock = blocks[0];
    const lastBlock = blocks[blocks.length - 1];
    const span = lastBlock.end_ts_us - firstBlock.start_ts_us;
    const sec = Math.floor(span / 1_000_000);
    const spanStr = sec < 3600 ? Math.floor(sec / 60) + 'm' : Math.floor(sec / 3600) + 'h' + Math.floor((sec % 3600) / 60) + 'm';
    $('corpus-summary').textContent =
      blocks.length + ' blocks · ' + fmtNum(totalChars) + ' chars · ' + spanStr + ' span';
  }

  async function tickCorpus() {
    if (corpusLoading) return;
    corpusLoading = true;
    try {
      const date = corpusDate || new Date().toISOString().slice(0, 10);
      const url = '/blocks?date=' + encodeURIComponent(date)
                + '&inline_ms='   + corpusInlineMs
                + '&paragraph_ms=' + corpusBlockMs;
      const r = await fetch(url);
      if (!r.ok) return;
      const data = await r.json();
      if (!data.ok) return;
      renderCorpusBlocks(data.date, data.blocks);
      renderCorpusSummary(data.date, data.blocks);
    } catch (_e) {
      // tolerated
    } finally {
      corpusLoading = false;
    }
  }

  // Raw mode state — when on, fetch /raw-text instead of /blocks.
  let corpusRawMode = false;
  let corpusGapMs   = 30_000;  // raw-mode section-break threshold

  function applyRawMode() {
    const on = corpusRawMode;
    $('corpus-blocks').hidden   = on;
    $('corpus-raw-text').hidden = !on;
    // Block-mode dropdowns are irrelevant in raw mode; raw-mode dropdown
    // is irrelevant in block mode. Mirror them so it's always clear which
    // controls apply.
    $('corpus-inline').disabled = on;
    $('corpus-block').disabled  = on;
    $('corpus-rawgap').disabled = !on;
  }

  // Server emits "\n\n\n------\n\n\n" between sections. Splitting on that
  // gives us individual sections we can reverse to show latest → oldest.
  const RAW_SECTION_DIVIDER = '\n\n\n------\n\n\n';

  async function tickCorpusRaw() {
    if (corpusLoading) return;
    corpusLoading = true;
    try {
      const date = corpusDate || new Date().toISOString().slice(0, 10);
      const url  = '/raw-text?date=' + encodeURIComponent(date)
                 + '&gap_ms=' + corpusGapMs;
      const r = await fetch(url);
      if (!r.ok) return;
      const data = await r.json();
      if (!data.ok) return;
      const target = $('corpus-raw-text');
      const text   = data.text || '';
      if (text.length === 0) {
        target.innerHTML = '<span style="color: var(--text-faint); font-style: italic">No typing captured on ' + escapeHtml(date) + '.</span>';
        $('corpus-summary').textContent = '';
      } else {
        // Reverse section order so newest material is at the top of the page.
        const sections = text.split(RAW_SECTION_DIVIDER);
        sections.reverse();
        target.textContent = sections.join(RAW_SECTION_DIVIDER);
        $('corpus-summary').textContent =
          fmtNum(text.length) + ' chars · ' + sections.length + ' sections · newest first';
      }
    } catch (_e) {
      // tolerated
    } finally {
      corpusLoading = false;
    }
  }

  // Initialize corpus controls once the DOM is ready (script runs at body end).
  (function initCorpus() {
    const today = new Date().toISOString().slice(0, 10);
    $('corpus-date').value = today;
    corpusDate = today;

    $('corpus-date').addEventListener('change', (ev) => {
      corpusDate = ev.target.value;
      corpusRawMode ? tickCorpusRaw() : tickCorpus();
    });
    $('corpus-inline').addEventListener('change', (ev) => {
      corpusInlineMs = parseInt(ev.target.value, 10);
      tickCorpus();
    });
    $('corpus-block').addEventListener('change', (ev) => {
      corpusBlockMs = parseInt(ev.target.value, 10);
      tickCorpus();
    });
    $('corpus-rawgap').addEventListener('change', (ev) => {
      corpusGapMs = parseInt(ev.target.value, 10);
      if (corpusRawMode) tickCorpusRaw();
    });
    $('corpus-raw-toggle').addEventListener('change', (ev) => {
      corpusRawMode = ev.target.checked;
      applyRawMode();
      corpusRawMode ? tickCorpusRaw() : tickCorpus();
    });
    $('corpus-refresh').addEventListener('click', () => {
      corpusRawMode ? tickCorpusRaw() : tickCorpus();
    });
    // Initialize the disabled-states correctly on first render.
    applyRawMode();
  })();

  // ───── ANALYTICS view ─────
  async function tickAnalytics() {
    const [t, a, h, c] = await Promise.all([
      fetch('/totals').then(r => r.json()).catch(() => null),
      fetch('/apps?limit=20').then(r => r.json()).catch(() => null),
      fetch('/hour-histogram').then(r => r.json()).catch(() => null),
      fetch('/char-histogram?limit=30').then(r => r.json()).catch(() => null),
    ]);
    if (t && t.totals) renderTotals(t.totals);
    if (a && a.apps) renderApps($('a-apps-list'), a.apps);
    if (h && h.hours) renderHourHist(h.hours);
    if (c && c.chars) renderCharHist(c.chars);
  }

  function renderTotals(t) {
    $('a-total').textContent = fmtNum(t.total);
    $('a-keydowns').textContent = fmtNum(t.keydowns);
    $('a-apps').textContent = fmtNum(t.apps);
    if (t.first_ts && t.last_ts) {
      const spanSec = (t.last_ts - t.first_ts) / 1e6;
      $('a-span').textContent = fmtDuration(spanSec);
    } else {
      $('a-span').textContent = '—';
    }
  }

  function renderHourHist(hours) {
    const max = Math.max(1, ...hours);
    const target = $('a-hour-hist');
    target.innerHTML = hours.map((c, h) => {
      const pct = (c / max * 100).toFixed(1);
      const hh = h.toString().padStart(2, '0');
      return '<div class="hour-bar" data-count="' + hh + ':00 — ' + fmtNum(c) + '" style="height:' + Math.max(2, pct) + '%"></div>';
    }).join('');
    const labels = $('a-hour-labels');
    labels.innerHTML = hours.map((_c, h) =>
      '<div class="hour-label">' + (h % 3 === 0 ? h.toString().padStart(2, '0') : '') + '</div>'
    ).join('');
  }

  function renderCharHist(chars) {
    const max = chars.length > 0 ? chars[0].count : 1;
    const target = $('a-char-hist');
    if (chars.length === 0) {
      target.innerHTML = '<div class="events-empty">No characters captured yet.</div>';
      return;
    }
    target.innerHTML = chars.map(c => {
      const ch = c.char || '';
      const cp = ch.charCodeAt(0);
      const special = ch === ' ' || ch === '\n' || ch === '\r' || ch === '\t' || cp < 32 || cp === 127;
      const glyph = decodeChar(ch, 0, 10);
      const pct = (c.count / max * 100).toFixed(1);
      return '<div class="char-tile">'
           +   '<div class="ch-fill" style="height:' + pct + '%"></div>'
           +   '<div class="ch-glyph' + (special ? ' special' : '') + '">' + escapeHtml(glyph) + '</div>'
           +   '<div class="ch-count">' + fmtNum(c.count) + '</div>'
           + '</div>';
    }).join('');
  }

  // ───── shared renderers ─────
  function renderEvents(target, events) {
    if (events.length === 0) {
      target.innerHTML = '<div class="events-empty">No events yet. Type something to see them stream in.</div>';
      return;
    }
    target.innerHTML = events.map(e => {
      const time     = fmtRelTime(e.ts);
      const mods     = decodeMods(e.mod_flags);
      const charText = decodeChar(e.characters, e.keycode, e.type);
      const sc       = isSpecialChar(e.characters, e.type) ? ' special' : '';
      const app      = shortBundle(e.app);
      return '<div class="event-row">'
           +   '<span class="e-time">' + escapeHtml(time) + '</span>'
           +   '<span class="e-mods">' + escapeHtml(mods) + '</span>'
           +   '<span class="e-char' + sc + '">' + escapeHtml(charText) + '</span>'
           +   '<span class="e-app" title="' + escapeHtml(e.app || '') + '">' + escapeHtml(app) + '</span>'
           + '</div>';
    }).join('');
  }

  function renderApps(target, apps) {
    if (apps.length === 0) {
      target.innerHTML = '<div class="events-empty">No data yet.</div>';
      return;
    }
    const max = apps[0].count || 1;
    target.innerHTML = apps.map(a => {
      const w = (a.count / max * 100).toFixed(1);
      return '<div class="app-row">'
           +   '<div class="bar-wrap"><span class="bar" style="width:' + w + '%"></span><span class="name">' + escapeHtml(a.app || '(unknown)') + '</span></div>'
           +   '<div class="count">' + fmtNum(a.count) + '</div>'
           + '</div>';
    }).join('');
  }

  function check(state) {
    if (state === 'ok')   return '<span class="check ok">✓</span>';
    if (state === 'warn') return '<span class="check warn">!</span>';
    if (state === 'bad')  return '<span class="check bad">✗</span>';
    return '<span class="check unk">?</span>';
  }

  function renderHealth(h, statusRunning) {
    if (!h || !h.ok) { $('health').innerHTML = ''; return; }
    const rows = [];
    const since = h.seconds_since_last_event;
    const everEvents = since != null && since >= 0;
    if (!h.tap_alive) {
      rows.push({st: 'bad', name: 'Event tap', val: 'CGEventTapCreate failed'});
    } else if (!statusRunning) {
      rows.push({st: 'ok', name: 'Event tap', val: 'installed (logging paused)'});
    } else if (!everEvents) {
      rows.push({st: 'bad', name: 'Event tap', val: 'installed but no events — TCC permission likely missing'});
    } else if (since >= 60) {
      rows.push({st: 'warn', name: 'Event tap', val: 'installed; last event was ' + since + 's ago'});
    } else {
      rows.push({st: 'ok', name: 'Event tap', val: 'receiving events'});
    }
    let st = 'unk', val = 'no events yet — try make permissions';
    if (everEvents) {
      val = since + 's ago';
      if (since < 30) st = 'ok';
      else if (since < 300) st = 'warn';
      else st = 'bad';
    }
    rows.push({st, name: 'Last keystroke', val});
    rows.push({
      st: h.db_writable ? 'ok' : 'bad',
      name: 'Database writable',
      val: h.db_writable ? 'yes' : 'no',
    });
    let dst = 'unk', dval = '—';
    if (h.disk_free_bytes != null && h.disk_free_bytes >= 0) {
      dval = fmtBytes(h.disk_free_bytes) + ' free';
      dst = h.disk_free_bytes > 1024 * 1024 * 1024 ? 'ok'
          : h.disk_free_bytes > 100 * 1024 * 1024 ? 'warn' : 'bad';
    }
    rows.push({st: dst, name: 'Disk space', val: dval});
    $('health').innerHTML = rows.map(r =>
      '<div class="health-row">' + check(r.st)
      + '<span class="name">' + r.name + '</span>'
      + '<span class="val">' + r.val + '</span></div>'
    ).join('');
  }

  // ───── ticking + scheduling ─────
  async function tick() {
    const s = await api('status');
    if (s.daemon_offline || !s.ok) {
      renderOffline(s.error);
      return;
    }
    renderStatusStrip(s);
    if ($('ver').textContent === 'v…') {
      const v = await api('version');
      $('ver').textContent = v.version ? 'v' + v.version : '';
    }

    if (activeRoute === 'home') {
      renderHomeMetrics(s);
      const h = await api('health');
      if (h.ok || h.tap_alive !== undefined) renderHealth(h, s.running);
      await tickHome();
    } else if (activeRoute === 'live') {
      updateLiveRate(s);
      await tickLive();
    } else if (activeRoute === 'corpus') {
      await (corpusRawMode ? tickCorpusRaw() : tickCorpus());
    } else if (activeRoute === 'analytics') {
      await tickAnalytics();
    }
    // Update at end so per-tick deltas compare to the previous tick's totals.
    lastEventsTotal = s.events_written_total;
    lastEventsAt = Date.now();
  }

  function schedulePolling() {
    if (timer) { clearInterval(timer); timer = null; }
    if (document.hidden) return;
    const ms = activeRoute === 'live' ? 1000
            : activeRoute === 'analytics' ? 6000
            : activeRoute === 'corpus' ? 15000
            : 2000;
    tick();
    timer = setInterval(tick, ms);
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (timer) { clearInterval(timer); timer = null; }
    } else {
      schedulePolling();
    }
  });

  // ───── boot ─────
  navigate(pathToRoute(window.location.pathname), false);
})();
</script>
</body>
</html>
"""

FAVICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">
<rect width="32" height="32" rx="6" fill="#14161b"/>
<text x="16" y="22" text-anchor="middle" font-size="20">🦊</text>
</svg>
"""


# -----------------------------------------------------------------------------
#  Entry point
# -----------------------------------------------------------------------------

def _run_extract(target: str) -> int:
    """CLI mode: write daily corpus .txt files. `target` is one of:
       today | yesterday | all | YYYY-MM-DD
    """
    if target == "all":
        dates = all_corpus_dates()
        if not dates:
            print("[extract] no events in the DB yet", file=sys.stderr)
            return 0
    elif target == "today":
        dates = [DateT.today().isoformat()]
    elif target == "yesterday":
        dates = [(DateT.today() - timedelta(days=1)).isoformat()]
    else:
        # Accept YYYY-MM-DD literal.
        try:
            DateT.fromisoformat(target)
        except ValueError:
            print(f"[extract] not a valid date: {target}", file=sys.stderr)
            print("[extract] expected: today | yesterday | all | YYYY-MM-DD", file=sys.stderr)
            return 2
        dates = [target]

    for d in dates:
        path = extract_to_file(d)
        # Show a small per-file summary so the user has a feel for size.
        try:
            blocks = segment_blocks(d)
            size_kb = path.stat().st_size / 1024
            print(f"[extract] {d}  →  {path}  ({len(blocks)} blocks, {size_kb:.1f} KB)",
                  file=sys.stderr)
        except Exception:
            print(f"[extract] {d}  →  {path}", file=sys.stderr)
    return 0


def main(argv: list[str]) -> int:
    if any(a in ("-h", "--help") for a in argv[1:]):
        print(
            "keylogarithm dashboard — local browser UI + corpus extractor\n"
            "\n"
            "Usage:\n"
            "  dashboard.py                       run the HTTP server (default)\n"
            "  dashboard.py --extract today       write today's corpus to data/corpus/\n"
            "  dashboard.py --extract yesterday   write yesterday's corpus\n"
            "  dashboard.py --extract YYYY-MM-DD  write a specific day's corpus\n"
            "  dashboard.py --extract all         write every day with data\n"
            "  dashboard.py --version             print version + exit\n"
            "\n"
            "When run as a server it listens on http://127.0.0.1:9876 and proxies\n"
            "/api requests to the daemon's Unix socket at <project>/data/logger.sock.\n"
        )
        return 0
    if any(a == "--version" for a in argv[1:]):
        print("plerooma-dashboard 0.1.0")
        return 0

    # --extract <target>
    if "--extract" in argv[1:]:
        i = argv.index("--extract")
        if i + 1 >= len(argv):
            print("[extract] missing target (try: today | yesterday | all | YYYY-MM-DD)",
                  file=sys.stderr)
            return 2
        return _run_extract(argv[i + 1])

    print(f"[dashboard] socket   = {SOCKET_PATH}", file=sys.stderr)
    print(f"[dashboard] listen   = http://{LISTEN_HOST}:{LISTEN_PORT}", file=sys.stderr)
    print(f"[dashboard] pid      = {os.getpid()}", file=sys.stderr)

    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    server.daemon_threads = True
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[dashboard] interrupted; shutting down", file=sys.stderr)
        server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
