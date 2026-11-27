"""Unit tests for usage_stats.py (pricing, Orchestrator attribution, quota math, multi-account & Relay ledger)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

SIDE_DIR = Path(__file__).resolve().parent.parent / "sidecars" / "context"
if str(SIDE_DIR) not in sys.path:
    sys.path.insert(0, str(SIDE_DIR))

spec = importlib.util.spec_from_file_location("usage_stats", SIDE_DIR / "usage_stats.py")
usage_stats = importlib.util.module_from_spec(spec)
spec.loader.exec_module(usage_stats)


def varint(n: int) -> bytes:
    n &= 0xFFFFFFFFFFFFFFFF
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def f(fn: int, val) -> bytes:
    if isinstance(val, int):
        return varint(fn << 3) + varint(val)
    if isinstance(val, str):
        val = val.encode("utf-8")
    return varint(fn << 3 | 2) + varint(len(val)) + val


def m(*parts: bytes) -> bytes:
    return b"".join(parts)


def make_db(path: Path, calls: list[dict], title: str = "Build feature") -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer NOT NULL DEFAULT 0, "
        "status integer NOT NULL DEFAULT 0, metadata blob, step_payload blob)"
    )
    conn.execute("CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob, size integer NOT NULL DEFAULT 0)")
    user_pb = m(f(1, 14), f(19, f(2, title)))
    conn.execute("INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (0, 14, 3, ?, ?)", (b"", user_pb))
    step_idx = 1
    for gen_idx, c in enumerate(calls):
        ts_start = int(c.get("ts_start", c["ts"]))
        ts_end = int(c["ts"])
        conn.execute("INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, 15, 3, ?, ?)",
                     (step_idx, f(1, f(1, ts_start)), b""))
        conn.execute("INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, 15, 3, ?, ?)",
                     (step_idx + 1, f(1, f(1, ts_end)), b""))
        usage_pb = m(
            f(2, c.get("in", 0)),
            f(3, c.get("out", 0)),
            f(4, c.get("cw", 0)),
            f(5, c.get("cr", 0)),
            f(9, c.get("think", 0)),
        )
        chat_pb = m(
            f(4, usage_pb),
            f(19, c.get("resp_model", "")) if c.get("resp_model") else b"",
            f(21, c.get("display", "")) if c.get("display") else b"",
        )
        packed_steps = varint(step_idx) + varint(step_idx + 1)
        gen_pb = m(
            f(1, chat_pb),
            f(2, packed_steps),
            f(3, f(28, c["planner"])) if c.get("planner") else b"",
        )
        conn.execute("INSERT INTO gen_metadata (idx, data) VALUES (?, ?)", (gen_idx, gen_pb))
        step_idx += 2
    conn.commit()
    conn.close()


class UsageStatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app_dir = self.root / "app" / "conversations"
        self.cli_dir = self.root / "antigravity-cli" / "conversations"
        self.app_dir.mkdir(parents=True)
        self.cli_dir.mkdir(parents=True)
        self.cache_file = self.root / "cache.json"
        self.ledger_file = self.root / "ledger.json"
        self.rules = usage_stats.load_pricing(None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_orchestrator_pricing_and_completion_timestamp(self):
        db = self.app_dir / "11111111-1111-1111-1111-111111111111.db"
        make_db(db, [
            # Orchestrator wrapper where planner_slug=orchestrator-neon, resp_model=gemini-4-hydrogen (executor step)
            {"ts_start": 1_700_000_000, "ts": 1_700_000_120, "planner": "gemini-pro-orchestrator-neon",
             "resp_model": "gemini-4-hydrogen", "display": "Orchestrator (Neon)", "in": 1_000_000, "out": 0},
            # Display-only Orchestrator (Argon) without planner/resp_model
            {"ts": 1_700_000_200, "display": "Orchestrator (Argon)", "in": 1_000_000, "out": 0},
        ])
        res = usage_stats.aggregate_session(db, self.rules, include_swarm=False)
        # Call 0 billed as Hydrogen ($1.50), Call 1 billed as Argon ($2.00) -> $3.50 total
        self.assertAlmostEqual(res["summary"]["cost_usd"], 3.50, places=4)
        # Completion timestamp (1_700_000_120) chosen over start step timestamp (1_700_000_000)
        self.assertEqual(res["started_at"], 1_700_000_120)

    def test_multi_account_relay_and_cli_sources(self):
        app_db = self.app_dir / "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.db"
        cli_db = self.cli_dir / "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.db"
        now = 1_750_000_000
        make_db(app_db, [{"ts": now - 600, "planner": "gemini-4-neon-high", "in": 1_000_000}], title="App session")

        # 1. Initial sync marks pre-existing calls as unassigned (Relay / API)
        s1 = usage_stats.sync_ledger(self.app_dir, self.cache_file, self.ledger_file,
                                     account_email="user1@example.com", now_ts=now, extra_dirs=[self.cli_dir])
        self.assertEqual(s1["unassigned_calls"], 1)

        # 2. Transfer unassigned calls to user1@example.com and set an alias
        c1 = usage_stats.claim_unassigned(self.ledger_file, "user1@example.com")
        self.assertEqual((c1["claimed"], c1["unassigned_calls"]), (1, 0))
        usage_stats.set_account_alias(self.ledger_file, "user1@example.com", "Main Pro")

        # 3. Add a CLI session while logged in as user2@example.com
        make_db(cli_db, [{"ts": now - 60, "planner": "gemini-4-carbon-high", "in": 1_000_000}], title="CLI session")
        usage_stats.sync_ledger(self.app_dir, self.cache_file, self.ledger_file,
                                account_email="user2@example.com", now_ts=now + 10, extra_dirs=[self.cli_dir])

        ledger = usage_stats.load_ledger(self.ledger_file)
        # Per-account history isolates user1 ($3.00 Neon) vs user2 ($4.00 Carbon from CLI)
        h_u1 = usage_stats.aggregate_history(self.app_dir, "all", None, None, self.rules, self.cache_file,
                                             ledger=ledger, account_mode="account", account_filter="user1@example.com",
                                             extra_dirs=[self.cli_dir])
        h_u2 = usage_stats.aggregate_history(self.app_dir, "all", None, None, self.rules, self.cache_file,
                                             ledger=ledger, account_mode="account", account_filter="user2@example.com",
                                             extra_dirs=[self.cli_dir])
        h_all = usage_stats.aggregate_history(self.app_dir, "all", None, None, self.rules, self.cache_file,
                                              ledger=ledger, account_mode="combined", extra_dirs=[self.cli_dir])
        self.assertAlmostEqual(h_u1["summary"]["cost_usd"], 3.00, places=4)
        self.assertAlmostEqual(h_u2["summary"]["cost_usd"], 4.00, places=4)
        self.assertEqual(h_u2["conversations"][0]["source"], "cli")
        self.assertAlmostEqual(h_all["summary"]["cost_usd"], 7.00, places=4)
        self.assertEqual(len(h_all["by_account"]), 2)

    def test_quota_delta_slope_and_early_reset(self):
        now = 1_750_010_000
        db = self.app_dir / "cccccccc-cccc-cccc-cccc-cccccccccccc.db"
        # Call 0 happened before surprise early reset; Call 1 ($3.00) happened after baseline (pct went 20% -> 30%)
        make_db(db, [
            {"ts": now - 7200, "planner": "gemini-4-neon-high", "in": 2_000_000},
            {"ts": now - 300, "planner": "gemini-4-neon-high", "in": 1_000_000},
        ])
        specs = [{
            "id": "gemini-5h",
            "duration_sec": 18000,
            "next_reset_ts": now + 7200,
            "min_start_ts": now - 3600,       # early reset cut off the -7200s call
            "baseline_ts": now - 1800,        # when user opened device, pct was already 20%
            "baseline_pct": 20.0,
            "used_pct": 30.0,                 # +10% for $3.00 local spend -> $30.00 est_total_usd!
            "source": "live",
        }]
        q = usage_stats.aggregate_quota_windows(self.app_dir, specs, self.rules, self.cache_file, now_ts=now)
        w = q["windows"]["gemini-5h"]
        self.assertTrue(w["early_reset"])
        self.assertEqual(w["est_method"], "delta")
        self.assertAlmostEqual(w["spent_usd"], 3.00, places=4)
        self.assertAlmostEqual(w["est_total_usd"], 30.00, places=2)


if __name__ == "__main__":
    unittest.main()
