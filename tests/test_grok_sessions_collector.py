"""Grok Build CLI: ~/.grok/sessions/<cwd>/<uuid>/usage.json -> usage_events."""

import json
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flightdeck import grok_sessions_collector as g
from flightdeck.db import open_db


def _usage(turns, primary="grok-4.7-build"):
    return {"sessionId": "01a266a9-ec5f-7d72-818c-e10c26c60aea",
            "updatedAt": "2026-12-11T20:35:11+00:00",
            "session": {"primaryModelId": primary}, "turns": turns}


class GrokSessionsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "sessions"
        self.sdir = self.root / "%2FUsers%2Fdoc%2Fvc" / "01a266a9-ec5f-7d72-818c-e10c26c60aea"
        self.sdir.mkdir(parents=True)
        self.f = self.sdir / "usage.json"
        self.f.write_text(json.dumps(_usage([
            {"turnNumber": 1, "endedAt": "2026-12-11T20:00:00+00:00", "inputTokens": 1000,
             "cachedReadTokens": 800, "cacheCreationTokens": 5, "outputTokens": 50,
             "reasoningTokens": 7, "costUsdTicks": 33360212000, "primaryModelId": "grok-4.7"},
            {"turnNumber": 2, "endedAt": "2026-12-11T20:05:00+00:00", "inputTokens": 300,
             "cachedReadTokens": 400, "outputTokens": 10},
        ])))

    def tearDown(self):
        self.tmp.cleanup()

    def test_discover_finds_usage_json(self):
        self.assertEqual(list(g.discover_files(self.root)), [self.f])
        self.assertEqual(list(g.discover_files(self.root / "nope")), [])

    def test_turn_mapping(self):
        rows = g.parse_file(self.f)
        self.assertEqual(len(rows), 2)
        sid, eid, model, ts, inp, out, cc, cr, reasoning, cwd, micros = rows[0]
        self.assertEqual(eid, "turn-1")
        self.assertEqual(model, "grok-4.7")
        # inputTokens INCLUDES the cached read: non-cached = 1000 - 800
        self.assertEqual((inp, out, cc, cr, reasoning), (200, 50, 5, 800, 7))
        self.assertEqual(cwd, "/Users/doc/vc")
        self.assertEqual(micros, 33360212000 // 10_000)   # 1 tick = 1e-10 USD

    def test_session_model_fallback_and_no_negative_input(self):
        r = g.parse_file(self.f)[1]
        self.assertEqual(r[2], "grok-4.7-build")   # turn without a model -> session's
        self.assertEqual(r[4], 0)                  # cached > input never goes negative
        self.assertIsNone(r[10])                   # no ticks -> priced from the table

    def test_rewritten_file_replaces_not_duplicates(self):
        conn = open_db(Path(self.tmp.name) / "u.db")
        g.insert_rows(conn, g.parse_file(self.f))
        g.insert_rows(conn, g.parse_file(self.f))
        n, cr = conn.execute("SELECT COUNT(*), SUM(cache_read_tokens) FROM usage_events"
                             " WHERE account_root='grok-build'").fetchone()
        self.assertEqual((n, cr), (2, 1200))
        conn.close()

    def test_garbage_file_is_empty(self):
        self.f.write_text("{not json")
        self.assertEqual(g.parse_file(self.f), [])


if __name__ == "__main__":
    unittest.main()
