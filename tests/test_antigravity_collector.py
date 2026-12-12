"""Antigravity CLI brain/<conv>/.system_generated/logs/chunks/*/*.jsonl."""

import json
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flightdeck import antigravity_collector as a
from flightdeck.db import open_db


def _step(i, model="gemini-4-neon-xhigh", inp=100, cr=1000, out=10):
    d = {"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE",
         "created_at": "2026-12-11T05:26:30Z"}
    if model is not None:
        d["model"] = model
    d.update({"input_tokens": inp, "cache_read_tokens": cr, "output_tokens": out,
              "content": "x" * 50})
    return json.dumps(d)


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "brain"
        self.chunks = self.root / "conv1" / ".system_generated" / "logs" / "chunks"
        (self.chunks / "transcript").mkdir(parents=True)
        (self.chunks / "transcript_full").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, kind, name, lines):
        p = self.chunks / kind / name
        p.write_text("\n".join(lines) + "\n")
        return p

    def test_columns_map_one_to_one(self):
        p = self._write("transcript", "00000000.jsonl", [_step(1, inp=16686, cr=189139, out=5)])
        self.assertEqual(a.parse_file(p, self.root),
                         [("conv1", "step-1", "gemini-4-neon-xhigh", "2026-12-11T05:26:30Z",
                           16686, 5, 189139)])

    def test_truncated_line_recovered_by_prefix_regex(self):
        cut = _step(2)[:-20]       # content cut off mid-string -> invalid JSON
        p = self._write("transcript", "00000000.jsonl", [cut])
        rows = a.parse_file(p, self.root)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1:3], ("step-2", "gemini-4-neon-xhigh"))

    def test_missing_model_falls_back_to_file_dominant_model(self):
        p = self._write("transcript", "00000000.jsonl",
                        [_step(1), _step(2), _step(3, model=None)])
        models = [r[2] for r in a.parse_file(p, self.root)]
        self.assertEqual(models, ["gemini-4-neon-xhigh"] * 3)

    def test_missing_model_falls_back_to_sibling_chunk(self):
        self._write("transcript", "00000000.jsonl", [_step(1), _step(2)])
        p = self._write("transcript", "00000001.jsonl", [_step(3, model=None)])
        self.assertEqual(a.parse_file(p, self.root)[0][2], "gemini-4-neon-xhigh")

    def test_no_model_anywhere_stays_none(self):
        p = self._write("transcript", "00000000.jsonl", [_step(1, model=None)])
        self.assertIsNone(a.parse_file(p, self.root)[0][2])

    def test_transcript_and_full_copies_collapse(self):
        conn = open_db(Path(self.tmp.name) / "u.db")
        for kind in ("transcript", "transcript_full"):
            p = self._write(kind, "00000000.jsonl", [_step(1), _step(2)])
            a.insert_rows(conn, a.parse_file(p, self.root))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0], 2)
        conn.close()

    def test_discover(self):
        p = self._write("transcript", "00000000.jsonl", [_step(1)])
        self.assertEqual(list(a.discover_files(self.root)), [p])


if __name__ == "__main__":
    unittest.main()
