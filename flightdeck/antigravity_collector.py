"""Antigravity CLI collector: ~/.gemini/antigravity-cli/brain/<conversation>/
.system_generated/logs/chunks/{transcript,transcript_full}/NNNNNNNN.jsonl.

Every model step is one JSONL record carrying its own usage (verified on disk):

    {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE",
     "created_at": "2026-12-11T05:26:30Z", "model": "gemini-4-neon-high",
     "input_tokens": 23919, "cache_read_tokens": 0, "output_tokens": 16959, ...}

Per step, not cumulative. `input_tokens` EXCLUDES the cached read (a step with
16,686 input carries 189,139 cache_read), so the columns map 1:1.

transcript/ and transcript_full/ are two copies of the same steps (68 of 73
conversations identical; the rest differ only in truncated text). Keying rows on
(conversation, step_index) with INSERT OR REPLACE collapses them to one.

Some lines are cut off mid-string (the `content` field is huge and truncated).
The usage fields come BEFORE content, so a regex over the line prefix recovers
them; without it those steps would be silently dropped.

The conversations/*.db files hold the same trajectories as protobuf blobs; the
JSONL is the readable copy, so it is the one we parse.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterator

INSERT_SQL = (
    "INSERT OR REPLACE INTO usage_events (provider, account_root, session_id, event_id,"
    " model, ts, input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens,"
    " cache_5m_tokens, cache_1h_tokens, reasoning_tokens, is_sidechain, agent_id, cwd,"
    " cost_micros) VALUES ('antigravity','antigravity',?,?,?,?,?,?,0,?,0,0,0,0,NULL,NULL,NULL)"
)

_PREFIX = re.compile(
    r'"step_index":\s*(\d+).*?"created_at":\s*"([^"]*)",\s*"model":\s*"([^"]*)",\s*'
    r'"input_tokens":\s*(\d+),\s*"cache_read_tokens":\s*(\d+),\s*"output_tokens":\s*(\d+)'
)


_MODEL = re.compile(r'"model":\s*"([^"]+)"')


def _dominant_model(rows: list) -> "str | None":
    counts: dict = {}
    for r in rows:
        if r[2]:
            counts[r[2]] = counts.get(r[2], 0) + 1
    return max(sorted(counts), key=lambda m: counts[m]) if counts else None


def conversation_model(path: Path, root: Path) -> "str | None":
    """The model a conversation ran on, from any of its other chunk files.

    A step occasionally omits "model" (7 such steps on 2026-12-12, all in
    gemini-4-neon-xhigh conversations). A conversation runs on one model, so
    its siblings name it.
    """
    conv = root / conversation_id(path, root)
    for f in sorted(conv.glob(".system_generated/logs/chunks/*/*.jsonl")):
        if f == path:
            continue
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"input_tokens"' in line:
                        m = _MODEL.search(line)
                        if m:
                            return m.group(1)
        except OSError:
            continue
    return None


def discover_files(root: Path) -> Iterator[Path]:
    if not root.is_dir():
        return
    yield from sorted(root.glob("*/.system_generated/logs/chunks/*/*.jsonl"))


def conversation_id(path: Path, root: Path) -> str:
    return path.relative_to(root).parts[0]


def parse_file(path: Path, root: Path) -> list[tuple]:
    conv = conversation_id(path, root)
    rows = []
    try:
        fh = open(path, "r", encoding="utf-8", errors="replace")
    except OSError:
        return rows
    with fh:
        for line in fh:
            if '"input_tokens"' not in line:
                continue
            try:
                r = json.loads(line)
                step, ts, model = r["step_index"], r.get("created_at"), r.get("model")
                inp, cr, out = (int(r.get("input_tokens") or 0), int(r.get("cache_read_tokens") or 0),
                                int(r.get("output_tokens") or 0))
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                m = _PREFIX.search(line)
                if not m:
                    continue
                step, ts, model = int(m[1]), m[2], m[3]
                inp, cr, out = int(m[4]), int(m[5]), int(m[6])
            rows.append((conv, f"step-{step}", model or None, ts, inp, out, cr))
    if any(r[2] is None for r in rows):
        # Session-model fallback: this file's dominant model, else a sibling's.
        fallback = _dominant_model(rows) or conversation_model(path, root)
        if fallback:
            rows = [r if r[2] else (r[0], r[1], fallback) + tuple(r[3:]) for r in rows]
    return rows


def insert_rows(conn, rows: list[tuple]) -> None:
    conn.executemany(INSERT_SQL, rows)
