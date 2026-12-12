"""Grok Build CLI collector: ~/.grok/sessions/<cwd>/<session-uuid>/usage.json.

The newer Grok CLI (grok-build) keeps its own per-session folders and never
writes ~/.grok/grok.db, which grok_collector reads -- so its sessions were
invisible. On 2026-12-12 they held 87M tokens against 36M in grok.db all-time.
The two stores share no session ids (grok.db ids are 12 hex chars, these are
uuid7), so both are collected and nothing is counted twice.

usage.json shape (verified on disk):

    {"sessionId": ..., "session": {...totals...},
     "turns": [{"turnNumber": 1, "endedAt": ISO, "inputTokens": N,
                "cachedReadTokens": N, "cacheCreationTokens": N,
                "outputTokens": N, "reasoningTokens": N, "totalTokens": N,
                "costUsdTicks": N, "primaryModelId": ...}, ...]}

Turns are PER-TURN, not cumulative: across all 27 sessions on disk the turns
sum exactly to the session totals. `inputTokens` INCLUDES the cached read
(totalTokens = inputTokens + outputTokens), the same convention as codex, so the
non-cached input column is inputTokens - cachedReadTokens.

costUsdTicks is provider-reported: 1 tick = 1e-10 USD, so micros = ticks / 1e4.

One row per (session, turn), INSERT OR REPLACE: the file is rewritten while a
session is live, and a turn's numbers are final once endedAt is set.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator
from urllib.parse import unquote

INSERT_SQL = (
    "INSERT OR REPLACE INTO usage_events (provider, account_root, session_id, event_id,"
    " model, ts, input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens,"
    " cache_5m_tokens, cache_1h_tokens, reasoning_tokens, is_sidechain, agent_id, cwd,"
    " cost_micros) VALUES ('grok','grok-build',?,?,?,?,?,?,?,?,0,0,?,0,NULL,?,?)"
)


def discover_files(root: Path) -> Iterator[Path]:
    if not root.is_dir():
        return
    yield from sorted(root.glob("*/*/usage.json"))


def parse_file(path: Path) -> list[tuple]:
    try:
        d = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(d, dict):
        return []
    sid = str(d.get("sessionId") or path.parent.name)
    cwd = unquote(path.parent.parent.name)
    session_model = (d.get("session") or {}).get("primaryModelId")
    rows = []
    for t in d.get("turns") or []:
        if not isinstance(t, dict):
            continue
        inp = int(t.get("inputTokens") or 0)
        cached = int(t.get("cachedReadTokens") or 0)
        ticks = t.get("costUsdTicks")
        rows.append((
            sid,
            f"turn-{t.get('turnNumber')}",
            t.get("primaryModelId") or session_model,
            t.get("endedAt") or d.get("updatedAt"),
            max(inp - cached, 0),
            int(t.get("outputTokens") or 0),
            int(t.get("cacheCreationTokens") or 0),
            cached,
            int(t.get("reasoningTokens") or 0),
            cwd,
            int(ticks) // 10_000 if ticks is not None else None,
        ))
    return rows


def insert_rows(conn, rows: list[tuple]) -> None:
    conn.executemany(INSERT_SQL, rows)
