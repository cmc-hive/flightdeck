"""viberank tool attribution, provider-reported cost, backfill, pricing,
per-provider reporting and token auth."""

import json
import tempfile
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flightdeck import export_viberank, report, submit
from flightdeck.db import (backfill_null_models, event_cost_usd, load_pricing,
                           open_db, refresh_pricing)

SQL = ("INSERT INTO usage_events (provider, account_root, session_id, event_id, model, ts,"
       " input_tokens, output_tokens, cache_creation_tokens, cache_read_tokens, cost_micros)"
       " VALUES (?,?,?,?,?,?,?,?,?,?,?)")
D = "2026-12-11T10:00:00.000Z"


def reconciles(day):
    """viberank src/lib/ccusage.ts reconciledAgentSlices: cent and token slop."""
    s_tok = sum(a["totalTokens"] for a in day["agents"])
    s_cost = sum(a["totalCost"] for a in day["agents"])
    return abs(s_cost - day["totalCost"]) <= 0.01 and abs(s_tok - day["totalTokens"]) <= 1


class AgentsExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "u.db"
        c = open_db(self.db)
        refresh_pricing(c)
        c.executemany(SQL, [
            ("claude", "main", "s1", "e1", "claude-opus-5-5", D, 10, 20, 30, 40, None),
            ("claude", "main", "s1", "e2", "gpt-5.5", D, 1, 2, 3, 4, None),
            ("claude", "main", "codex:019d", "av-ord:1", "gpt-5.4", D, 5, 5, 0, 5, None),
            ("claude", "main", "gemini:8dd", "av-ord:2", "gemini-3-flash-preview", D, 3, 3, 0, 0, None),
            ("codex", "codex", "019e", "rollout-total", "gpt-5.6-sol", D, 100, 10, 0, 900, None),
            ("grok", "grok-build", "u1", "turn-1", "grok-4.7-build", D, 200, 50, 5, 800, 3_336_021),
            ("grok", "grok", "abc", "7", "grok-4.6", D, 1000, 100, 0, 0, 0),   # reported 0 -> priced
            ("antigravity", "antigravity", "c1", "step-1", "gemini-4-neon-xhigh", D, 16686, 5, 0, 189139, None),
            ("claude", "main", "s2", "e3", "<synthetic>", D, 0, 0, 0, 0, None),
            ("claude", "main", "s3", "e4", None, "2026-12-10T10:00:00.000Z", 9, 9, 0, 0, None),
        ])
        c.commit()
        c.close()
        self.payload = export_viberank.build(db_path=self.db, include_archive=False)
        self.day = next(d for d in self.payload["daily"] if d["date"] == "2026-12-11")

    def tearDown(self):
        self.tmp.cleanup()

    def test_metadata_agents_are_viberank_tool_keys(self):
        self.assertEqual(self.day["metadata"]["agents"],
                         ["antigravity", "claude", "codex", "gemini", "grok"])

    def test_agent_split_reconciles_with_every_day(self):
        for d in self.payload["daily"]:
            self.assertTrue(reconciles(d), d["date"])
            for k in ("inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens"):
                self.assertEqual(d[k], sum(a[k] for a in d["agents"]))

    def test_prefixed_agentsview_sessions_attribute_to_their_tool(self):
        ag = {a["agent"]: a for a in self.day["agents"]}
        self.assertEqual(ag["codex"]["totalTokens"], 100 + 10 + 900 + 15)
        self.assertEqual(ag["gemini"]["totalTokens"], 6)
        # gpt-5.5 through a Claude Code shell is Claude Code usage
        self.assertEqual(ag["claude"]["totalTokens"], 100 + 10)

    def test_provider_reported_cost_used_and_zero_report_priced(self):
        ag = {a["agent"]: a for a in self.day["agents"]}
        pricing = load_pricing(open_db(self.db))
        priced_46, _ = event_cost_usd(pricing, {"model": "grok-4.6", "cost_micros": None, "day": "2026-12-11",
                                                "input_tokens": 1000, "output_tokens": 100})
        self.assertGreater(priced_46, 0)
        self.assertAlmostEqual(ag["grok"]["totalCost"], 3.336021 + priced_46, places=6)

    def test_new_models_priced_and_synthetic_unknown_kept(self):
        mb = {m["modelName"]: m for d in self.payload["daily"] for m in d["modelBreakdowns"]}
        self.assertGreater(mb["gemini-4-neon-xhigh"]["cost"], 0)
        self.assertIn("<synthetic>", mb)
        self.assertIn("unknown", mb)          # NULL model with no sibling stays visible
        self.assertEqual(self.payload["totals"]["totalTokens"],
                         sum(d["totalTokens"] for d in self.payload["daily"]))


class PricingTests(unittest.TestCase):
    def test_cards_added(self):
        tmp = tempfile.TemporaryDirectory()
        c = open_db(Path(tmp.name) / "u.db")
        refresh_pricing(c)
        p = load_pricing(c)
        for model in ("grok-4.7-build", "gemini-4-neon-xhigh", "gemini-4-carbon-low",
                      "gpt-6.2-astra", "gpt-6-luna", "claude-haiku-5-5"):
            cost, _ = event_cost_usd(p, {"model": model, "cost_micros": None, "day": "2026-12-11",
                                         "input_tokens": 1_000_000})
            self.assertGreater(cost, 0, model)
        # haiku-5-5 must not fall to haiku-4's card
        cost, _ = event_cost_usd(p, {"model": "claude-haiku-5-5", "cost_micros": None,
                                     "day": "2026-12-11", "input_tokens": 1_000_000})
        self.assertAlmostEqual(cost, 0.10)
        c.close()
        tmp.cleanup()


class BackfillTests(unittest.TestCase):
    def test_null_models_take_session_dominant_model_only(self):
        tmp = tempfile.TemporaryDirectory()
        c = open_db(Path(tmp.name) / "u.db")
        c.executemany(SQL, [
            ("antigravity", "antigravity", "c1", "step-1", "gemini-4-neon-xhigh", D, 1, 1, 0, 0, None),
            ("antigravity", "antigravity", "c1", "step-2", "gemini-4-neon-xhigh", D, 1, 1, 0, 0, None),
            ("antigravity", "antigravity", "c1", "step-3", None, D, 1, 1, 0, 0, None),
            ("claude", "main", "codex:x", "av-ord:1", None, D, 1, 1, 0, 0, None),
            ("claude", "main", "codex:x", "av-ord:2", "gpt-5.4", D, 1, 1, 0, 0, None),
            ("claude", "main", "lonely", "e1", None, D, 1, 1, 0, 0, None),
        ])
        self.assertEqual(backfill_null_models(c), 2)
        got = dict(((s, e), m) for s, e, m in c.execute(
            "SELECT session_id, event_id, model FROM usage_events"))
        self.assertEqual(got[("c1", "step-3")], "gemini-4-neon-xhigh")
        self.assertEqual(got[("codex:x", "av-ord:1")], "gpt-5.4")
        self.assertIsNone(got[("lonely", "e1")])
        self.assertEqual(backfill_null_models(c), 0)   # idempotent
        c.close()
        tmp.cleanup()


class ReportProviderRowsTests(unittest.TestCase):
    def test_codex_and_grok_are_their_own_rows(self):
        tmp = tempfile.TemporaryDirectory()
        db = Path(tmp.name) / "u.db"
        c = open_db(db)
        refresh_pricing(c)
        c.execute("INSERT INTO usage_events (provider, account_root, session_id, event_id, model, ts,"
                  " input_tokens, output_tokens, is_sidechain) VALUES"
                  " ('claude','main','s','e','claude-opus-5', ?, 10, 10, 1)", (D,))
        c.executemany(SQL, [
            ("codex", "codex", "r", "rollout-total", "gpt-5.5", D, 100, 0, 0, 0, None),
            ("grok", "grok", "g", "1", "grok-4.6", D, 50, 0, 0, 0, 1000),
        ])
        c.commit()
        c.close()
        data = report.gather(since="24h", now="2026-12-11T12:00:00.000Z", db_path=db)
        by = data["delegation"]["no_dimension_by_provider"]
        self.assertEqual(sorted(by), ["codex", "grok"])
        self.assertEqual(by["codex"]["total_tokens"], 100)
        text = report.render_human(data)
        self.assertIn("codex", text)
        self.assertIn("by provider", text)
        tmp.cleanup()


class SubmitTokenTests(unittest.TestCase):
    TOKEN = "vbr_" + "A" * 43

    def test_token_from_env_sends_bearer(self):
        import os
        import urllib.request
        seen = {}

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return b"{}"

        def fake_urlopen(req, timeout=60):
            seen.update({k.lower(): v for k, v in req.header_items()})
            return Resp()

        old_env, old_open = os.environ.get("VIBERANK_TOKEN"), urllib.request.urlopen
        os.environ["VIBERANK_TOKEN"] = self.TOKEN
        urllib.request.urlopen = fake_urlopen
        try:
            submit.post({"daily": [], "totals": {}}, "cmc-hive", endpoint="https://example.invalid")
        finally:
            urllib.request.urlopen = old_open
            if old_env is None:
                os.environ.pop("VIBERANK_TOKEN", None)
            else:
                os.environ["VIBERANK_TOKEN"] = old_env
        self.assertEqual(seen.get("authorization"), "Bearer " + self.TOKEN)
        self.assertEqual(seen.get("x-github-user"), "cmc-hive")

    def test_token_shape_and_config_file(self):
        self.assertTrue(submit.looks_like_token(self.TOKEN))
        self.assertFalse(submit.looks_like_token("vbr_short"))
        self.assertFalse(submit.looks_like_token(None))
        tmp = tempfile.TemporaryDirectory()
        cfg = Path(tmp.name) / "config.json"
        cfg.write_text(json.dumps({"token": self.TOKEN}))
        import os
        old_cfg, old_env = submit.CONFIG_FILE, os.environ.pop("VIBERANK_TOKEN", None)
        submit.CONFIG_FILE = cfg
        try:
            self.assertEqual(submit.api_token(), self.TOKEN)
            cfg.write_text("{}")
            self.assertIsNone(submit.api_token())
        finally:
            submit.CONFIG_FILE = old_cfg
            if old_env is not None:
                os.environ["VIBERANK_TOKEN"] = old_env
        tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
