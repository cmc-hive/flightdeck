"""flightdeck export --viberank -- ccusage-compatible leaderboard payload.

viberank (https://www.viberank.app, source: sculptdotfun/viberank) ingests
ccusage --json-shaped data: a daily array of per-date token/cost entries
plus a totals object. Its /api/submit route requires totals fields
inputTokens, outputTokens, cacheCreationTokens, cacheReadTokens, totalCost,
totalTokens, and a non-empty daily array; per-day modelBreakdowns are
accepted and sanitized field-by-field.

TOOL ATTRIBUTION. viberank decides which tool (harness) a day belongs to from
metadata.agents, or failing that from model-name prefixes
(src/lib/ccusage.ts inferToolFromModel), which knows only claude*, gemini*,
deepseek* and *codex*. Without agents every gpt-*, grok-*, glm, qwen, kimi and
minimax model landed in "other". So each day now carries:

  * metadata.agents  -- the tools that ran that day (viberank tool keys)
  * agents[]         -- the ccusage --by-agent split: one slice per tool with
                        token counts and totalCost

viberank keeps a split only if it reconciles with its row (cost within $0.01,
tokens within 1 -- reconciledAgentSlices in src/lib/ccusage.ts). Here the day
totals are BUILT from the slices, so they reconcile exactly by construction.

COST. Provider-reported cost (cost_micros > 0: grok, grok-build) is used as
reported. Everything else -- and any grok row that reported 0 -- is priced
from the pricing table. Rows are split per event, never per bucket, so a
bucket mixing reported and unreported rows is still costed correctly.

Nothing is filtered: <synthetic>, unknown and archive rows ship as they are.

This module NEVER submits anything. It writes a file and prints the manual
submission paths. The only data in the payload: aggregate daily token counts,
model names, tool names and computed USD cost. No prompts, no file paths, no
project or session names.
"""

from __future__ import annotations

import json
from pathlib import Path

from .db import event_cost_usd, load_pricing, open_db
from .paths import FLIGHTDECK_DIR

DEFAULT_OUT = FLIGHTDECK_DIR / "viberank-cc.json"

WHAT_LEAVES = (
    "aggregate daily token counts + model names + tool names + computed USD cost"
    " - no content, no paths, no project or session names"
)

# flightdeck provider -> viberank tool key (src/lib/utils.ts TOOL_LABELS).
# A provider is the CONFIG DIR / harness a session ran in, which is exactly
# viberank's notion of a tool: gpt-5.5 driven through a Claude Code shell is
# Claude Code usage.
AGENT_FOR_PROVIDER = {
    "claude": "claude",
    "ollama": "claude",          # Claude Code shell pointed at a local backend
    "deepseek": "deepseek",      # viberank: "DeepSeek Harness"
    "codex": "codex",
    "grok": "grok",              # grok.db and grok-build both: "Grok Build"
    "antigravity": "antigravity",
    "kimi": "kimi",
    "gemini": "gemini",
}


def agent_for(provider, session_prefix=""):
    """viberank tool key for a row.

    agentsview_import filed codex/gemini sessions it indexed under provider
    "claude" with a "codex:" / "gemini:" session-id prefix; those are not
    Claude Code usage, so the prefix wins.
    """
    if session_prefix == "codex:":
        return "codex"
    if session_prefix == "gemini:":
        return "gemini"
    p = (provider or "unknown").lower()
    return AGENT_FOR_PROVIDER.get(p, p)


_TOKEN_KEYS = ("inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens")


def _new_day(day):
    return {"date": day, "_models": {}, "_agents": {}}


def _add(days, day, agent, model, inp, out, cc, cr, cost):
    d = days.setdefault(day, _new_day(day))
    a = d["_agents"].setdefault(agent, {"agent": agent, "inputTokens": 0, "outputTokens": 0,
                                        "cacheCreationTokens": 0, "cacheReadTokens": 0,
                                        "cost": 0.0})
    m = d["_models"].setdefault(model, {"modelName": model, "inputTokens": 0, "outputTokens": 0,
                                        "cacheCreationTokens": 0, "cacheReadTokens": 0,
                                        "cost": 0.0})
    for e in (a, m):
        e["inputTokens"] += inp
        e["outputTokens"] += out
        e["cacheCreationTokens"] += cc
        e["cacheReadTokens"] += cr
        e["cost"] += cost


def build(db_path=None, include_archive=True):
    conn = open_db(db_path)
    pricing = load_pricing(conn)
    # Two token sets per bucket: everything (for the token columns) and the
    # rows WITHOUT a positive provider-reported cost (the part to price).
    cur = conn.execute(
        """
        SELECT substr(ts, 1, 10) AS day, provider,
               CASE WHEN session_id LIKE 'codex:%' THEN 'codex:'
                    WHEN session_id LIKE 'gemini:%' THEN 'gemini:' ELSE '' END AS sp,
               model, service_tier,
               SUM(input_tokens), SUM(output_tokens),
               SUM(cache_creation_tokens), SUM(cache_read_tokens),
               SUM(CASE WHEN cost_micros > 0 THEN 0 ELSE input_tokens END),
               SUM(CASE WHEN cost_micros > 0 THEN 0 ELSE output_tokens END),
               SUM(CASE WHEN cost_micros > 0 THEN 0 ELSE cache_creation_tokens END),
               SUM(CASE WHEN cost_micros > 0 THEN 0 ELSE cache_read_tokens END),
               SUM(CASE WHEN cost_micros > 0 THEN 0 ELSE cache_5m_tokens END),
               SUM(CASE WHEN cost_micros > 0 THEN 0 ELSE cache_1h_tokens END),
               SUM(CASE WHEN cost_micros > 0 THEN cost_micros ELSE 0 END)
        FROM usage_events
        WHERE ts IS NOT NULL AND length(ts) >= 10
        GROUP BY day, provider, sp, model, service_tier
        ORDER BY day, model
        """
    )
    days = {}
    # service_tier is in the GROUP BY: the priority multiplier is per-request,
    # so a standard and a priority row must not share a cost bucket.
    for (day, provider, sp, model, tier, inp, out, cc, cr,
         u_inp, u_out, u_cc, u_cr, u_c5, u_c1, reported) in cur:
        model = model or "unknown"
        priced, _ = event_cost_usd(
            pricing,
            {
                "model": model, "cost_micros": None, "service_tier": tier, "day": day,
                "input_tokens": u_inp or 0, "output_tokens": u_out or 0,
                "cache_creation_tokens": u_cc or 0, "cache_read_tokens": u_cr or 0,
                "cache_5m_tokens": u_c5 or 0, "cache_1h_tokens": u_c1 or 0,
            },
        )
        cost = priced + (reported or 0) / 1e6
        _add(days, day, agent_for(provider, sp), model,
             int(inp or 0), int(out or 0), int(cc or 0), int(cr or 0), cost)
    if include_archive:
        _add_archive(conn, days, pricing)

    conn.close()
    return _finalize(days)


def _finalize(days):
    """Round each slice once, then BUILD every total from the rounded slices,
    so the agent split reconciles with its day to the cent and the token."""
    daily = []
    totals = {k: 0 for k in _TOKEN_KEYS}
    totals["totalTokens"] = 0
    totals["totalCost"] = 0.0
    for day in sorted(days):
        raw = days[day]
        agents = []
        for name in sorted(raw["_agents"]):
            a = raw["_agents"][name]
            s = {"agent": name}
            for k in _TOKEN_KEYS:
                s[k] = a[k]
            s["totalTokens"] = sum(a[k] for k in _TOKEN_KEYS)
            s["totalCost"] = round(a["cost"], 6)
            agents.append(s)
        breakdowns = []
        for name in sorted(raw["_models"]):
            m = raw["_models"][name]
            b = {"modelName": name}
            for k in _TOKEN_KEYS:
                b[k] = m[k]
            b["cost"] = round(m["cost"], 6)
            breakdowns.append(b)
        d = {"date": day}
        for k in _TOKEN_KEYS:
            d[k] = sum(a[k] for a in agents)
        d["totalTokens"] = sum(a["totalTokens"] for a in agents)
        d["totalCost"] = round(sum(a["totalCost"] for a in agents), 6)
        d["modelsUsed"] = sorted(raw["_models"])
        d["modelBreakdowns"] = breakdowns
        d["agents"] = agents
        d["metadata"] = {"agents": [a["agent"] for a in agents]}
        daily.append(d)
        for k in _TOKEN_KEYS + ("totalTokens",):
            totals[k] += d[k]
        totals["totalCost"] += d["totalCost"]
    totals["totalCost"] = round(totals["totalCost"], 6)
    return {"daily": daily, "totals": totals}


def _add_archive(conn, days, pricing):
    """Fold in recovered sessions whose transcripts no longer exist.

    These are real, billed tokens -- 27B of this estate -- that per-event rows
    cannot represent because the transcripts were deleted before anything
    indexed them message-by-message. Two contributions, both additive and
    neither able to double-count:

      * sessions with NO per-event rows at all -- added whole;
      * sessions where the archive saw MORE than the per-event data (it
        captured subagent transcripts the index missed) -- only the positive
        delta is added.

    Precision caveat: an archive row is dated by its session, so a multi-day
    session lands on its start date. Token totals are right; day placement is
    coarser than the per-event portion.

    The archive holds Claude Code transcripts only, so it ships as tool
    "claude" (models like glm-5.1 in it ran through a Claude Code shell).
    <synthetic> archive rows (the rig pool, May-Jun 2026) are real tokens
    and are kept.
    """
    tok = "input_tokens+output_tokens+cache_creation_tokens+cache_read_tokens"
    per_event, per_event_day = {}, {}
    for sid, t, day in conn.execute(
        "SELECT session_id, SUM(" + tok + "), MIN(substr(ts,1,10)) FROM usage_events GROUP BY session_id"
    ):
        per_event[sid[:11]] = per_event.get(sid[:11], 0) + (t or 0)
        per_event_day.setdefault(sid[:11], day)

    agg = {}
    try:
        rows = conn.execute(
            """SELECT source_file, day, model, input_tokens, output_tokens,
                      cache_creation_tokens, cache_read_tokens, cost_micros
               FROM archived_usage WHERE still_on_disk = 0"""
        ).fetchall()
    except Exception:
        return
    for source_file, day, model, inp, out, cc, cr, cost_micros in rows:
        sid = (source_file.split("mc-cache:", 1)[1] if source_file.startswith("mc-cache:")
               else Path(source_file).stem)[:11]
        e = agg.setdefault(sid, {"day": day, "model": model, "i": 0, "o": 0,
                                 "cc": 0, "cr": 0, "cost": None})
        e["i"] += inp or 0; e["o"] += out or 0
        e["cc"] += cc or 0; e["cr"] += cr or 0
        if cost_micros is not None:
            e["cost"] = (e["cost"] or 0) + cost_micros
        if not e["day"] and day:
            e["day"] = day
        if not e["model"] and model:
            e["model"] = model

    for sid, e in agg.items():
        total = e["i"] + e["o"] + e["cc"] + e["cr"]
        if not total:
            continue
        seen = per_event.get(sid, 0)
        if seen >= total:
            continue                      # per-event already covers it
        scale = (total - seen) / total    # add only the shortfall
        day = e["day"] or per_event_day.get(sid)
        if not day or len(day) < 10:
            continue
        model = e["model"] or "claude-unknown"
        inp, out = int(e["i"] * scale), int(e["o"] * scale)
        cc, cr = int(e["cc"] * scale), int(e["cr"] * scale)
        # A cost the archive recorded beats anything inferred; scaled by the
        # same shortfall factor as the tokens so the two never disagree.
        recorded = int(e["cost"] * scale) if e.get("cost") is not None else None
        cost, _ = event_cost_usd(pricing, {
            "model": model, "cost_micros": recorded, "day": day,
            "input_tokens": inp, "output_tokens": out,
            "cache_creation_tokens": cc, "cache_read_tokens": cr,
            "cache_5m_tokens": 0, "cache_1h_tokens": 0})
        _add(days, day, "claude", model, inp, out, cc, cr, cost)


def run(out=None):
    payload = build()
    if not payload["daily"]:
        raise SystemExit("no usage rows in the DB - run 'flightdeck collect' first")
    out_path = Path(out) if out else DEFAULT_OUT
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2))
    t = payload["totals"]
    by_agent = {}
    for d in payload["daily"]:
        for a in d["agents"]:
            e = by_agent.setdefault(a["agent"], [0, 0.0])
            e[0] += a["totalTokens"]
            e[1] += a["totalCost"]
    print("wrote %s" % out_path)
    print("  %d days, %s tokens, est $%s (subagent events counted once)"
          % (len(payload["daily"]), format(t["totalTokens"], ","), format(t["totalCost"], ",.2f")))
    for name, (tok, cost) in sorted(by_agent.items(), key=lambda kv: -kv[1][0]):
        print("    %-12s%18s tok  $%12s" % (name, format(tok, ","), format(cost, ",.2f")))
    print()
    print("flightdeck never submits for you. To put this on the board:")
    print("  a) sign in with GitHub at https://www.viberank.app and upload the file, or")
    print("  b) run 'npx viberank-cli login' once, then"
          " 'flightdeck submit --viberank --user <handle> --yes'"
          " (sends the saved token, so the row is GitHub-verified)")
    print("data that leaves this machine if you do: %s" % WHAT_LEAVES)
