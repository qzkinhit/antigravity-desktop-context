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
        end_md_parts = [f(1, f(1, ts_start))]
        if c.get("ts_completed"):
            end_md_parts.append(f(7, f(1, int(c["ts_completed"]))))
        pr_parts = []
        if c.get("reply_text"):
            pr_parts.append(f(1, c["reply_text"]))
        if c.get("sig_blob"):
            pr_parts.append(f(14, c["sig_blob"]))
        step_pb_end = f(20, m(*pr_parts)) if pr_parts else b""
        conn.execute("INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, 15, 3, ?, ?)",
                     (step_idx, f(1, f(1, ts_start)), b""))
        conn.execute("INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (?, 15, 3, ?, ?)",
                     (step_idx + 1, m(*end_md_parts) if c.get("ts_completed") else f(1, f(1, ts_end)), step_pb_end))
        usage_pb = m(
            f(1, c["enum_id"]) if c.get("enum_id") else b"",
            f(2, c.get("in", 0)),
            f(3, c.get("out", 0)),
            f(4, c.get("cw", 0)),
            f(5, c.get("cr", 0)),
            f(6, c["u6"]) if c.get("u6") else b"",
            f(7, c["u7"]) if c.get("u7") else b"",
            f(9, c.get("think", 0)),
        )
        m20_pb = f(20, m(f(1, "model_enum"), f(2, c["m20_enum"]))) if c.get("m20_enum") else b""
        d11_pb = f(11, f(1, int(c["ttft_s"]))) if c.get("ttft_s") else b""
        d12_pb = f(12, f(1, int(c["stream_s"]))) if c.get("stream_s") else b""
        chat_pb = m(
            f(4, usage_pb),
            d11_pb,
            d12_pb,
            f(19, c.get("resp_model", "")) if c.get("resp_model") else b"",
            m20_pb,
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

        # 1a. Initial sync while in Relay / signed-out mode (account_email="") marks calls as unassigned
        s1 = usage_stats.sync_ledger(self.app_dir, self.cache_file, self.ledger_file,
                                     account_email="", now_ts=now, extra_dirs=[self.cli_dir])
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

        # 4. Verify CLI usage is included in Quota Progress windows and surfaces cli_calls/cli_cost_usd
        q_all = usage_stats.aggregate_quota_windows(
            self.app_dir,
            [{"id": "gemini-5h", "pool": "gemini", "duration_sec": 18000, "next_reset_ts": now + 3600, "used_pct": 14.0, "source": "live"}],
            self.rules,
            self.cache_file,
            now_ts=now + 10,
            ledger=ledger,
            account_mode="combined",
            extra_dirs=[self.cli_dir],
        )
        gw = q_all["windows"]["gemini-5h"]
        self.assertAlmostEqual(gw["spent_usd"], 7.00, places=4)
        self.assertEqual(gw["cli_calls"], 1)
        self.assertAlmostEqual(gw["cli_cost_usd"], 4.00, places=4)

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

    def test_first_init_signed_in_attributes_existing_opus_and_gemini_calls(self):
        now = 1_750_020_000
        db = self.app_dir / "dddddddd-dddd-dddd-dddd-dddddddddddd.db"
        make_db(db, [
            {"ts": now - 300, "enum_id": 1402, "resp_model": "MODEL_PLACEHOLDER_M402", "in": 1_000_000, "out": 0},
        ])
        s = usage_stats.sync_ledger(self.app_dir, self.cache_file, self.ledger_file,
                                    account_email="pro@example.com", now_ts=now)
        self.assertEqual(s["unassigned_calls"], 0)
        self.assertEqual(s["accounts"][0]["email"], "pro@example.com")
        self.assertEqual(s["accounts"][0]["calls"], 1)

    def test_two_pool_opus_and_gpt_oss_isolation_and_long_thinking_completion_ts(self):
        now = 1_750_030_000
        db = self.app_dir / "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee.db"
        # Turn 0: Gemini 4 Carbon ($4.00/1M in)
        # Turn 1: Claude Opus 5.5 High via placeholder + enum_id=1402, long thinking:
        #         created at now - 300s, completed at now - 160s (+140s thinking), server resetTime = (now - 158s) + 18000!
        # Turn 2: Claude Opus 5.5 via Vertex publisher prefix ($4.00/1M in)
        # Turn 3: GPT-OSS 120B via Vertex maas slug ($0.15/1M in)
        make_db(db, [
            {"ts": now - 400, "planner": "gemini-4-carbon-high", "in": 1_000_000},
            {"ts_start": now - 300, "ts": now - 300, "ts_completed": now - 160,
             "enum_id": 1402, "resp_model": "MODEL_PLACEHOLDER_M402", "in": 1_000_000},
            {"ts": now - 100, "resp_model": "publishers/anthropic/models/claude-opus-5-5@default", "in": 500_000},
            {"ts": now - 50, "resp_model": "openai/gpt-oss-120b-maas", "in": 1_000_000},
        ])
        usage_stats.sync_ledger(self.app_dir, self.cache_file, self.ledger_file,
                                account_email="pro@example.com", now_ts=now)
        ledger = usage_stats.load_ledger(self.ledger_file)

        # Server anchored 3p-5h right when Turn 1 completed (2s after step completion timestamp)
        claude_5h_reset = (now - 158) + 18000
        claude_1w_reset = (now - 158) + 604800
        gemini_5h_reset = (now - 399) + 18000
        gemini_1w_reset = (now - 399) + 604800

        specs = [
            {"id": "gemini-5h", "pool": "gemini", "duration_sec": 18000, "next_reset_ts": gemini_5h_reset, "used_pct": 10.0, "source": "live"},
            {"id": "gemini-1w", "pool": "gemini", "duration_sec": 604800, "next_reset_ts": gemini_1w_reset, "used_pct": 4.0, "source": "live"},
            {"id": "claude-5h", "pool": "claude", "duration_sec": 18000, "next_reset_ts": claude_5h_reset, "used_pct": 25.0, "source": "live"},
            {"id": "claude-1w", "pool": "claude", "duration_sec": 604800, "next_reset_ts": claude_1w_reset, "used_pct": 12.5, "source": "live"},
        ]
        q = usage_stats.aggregate_quota_windows(
            self.app_dir, specs, self.rules, self.cache_file,
            now_ts=now, ledger=ledger, account_mode="account", account_filter="pro@example.com",
        )
        g5 = q["windows"]["gemini-5h"]
        g1 = q["windows"]["gemini-1w"]
        c5 = q["windows"]["claude-5h"]
        c1 = q["windows"]["claude-1w"]

        # Gemini pool ONLY gets Turn 0 ($4.00)
        self.assertEqual(g5["summary"]["calls"], 1)
        self.assertAlmostEqual(g5["spent_usd"], 4.00, places=4)
        self.assertAlmostEqual(g1["spent_usd"], 4.00, places=4)

        # Claude / 3P pool gets Turn 1 ($4.00) + Turn 2 ($2.00) + Turn 3 ($0.15) = $6.15 (3 calls)
        self.assertEqual(c5["summary"]["calls"], 3)
        self.assertAlmostEqual(c5["spent_usd"], 6.15, places=4)
        self.assertAlmostEqual(c5["est_total_usd"], 24.60, places=2)
        self.assertEqual(c1["summary"]["calls"], 3)
        self.assertAlmostEqual(c1["spent_usd"], 6.15, places=4)
        self.assertAlmostEqual(c1["est_total_usd"], 49.20, places=2)

    def test_steps_model_usage_fallback_when_gen_metadata_unflushed(self):
        now = 1_750_040_000
        db = self.app_dir / "ffffffff-ffff-ffff-ffff-ffffffffffff.db"
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer NOT NULL DEFAULT 0, "
            "status integer NOT NULL DEFAULT 0, metadata blob, step_payload blob)"
        )
        conn.execute("CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob, size integer NOT NULL DEFAULT 0)")
        # Step 1 is a completed Claude Opus 5.5 (Medium, enum 1401) turn recorded in steps.metadata.field(9)
        u9 = m(f(1, 1401), f(2, 500_000), f(3, 100_000))
        md = m(f(1, f(1, now - 60)), f(7, f(1, now - 30)), f(9, u9))
        conn.execute("INSERT INTO steps (idx, step_type, status, metadata, step_payload) VALUES (1, 15, 3, ?, ?)", (md, b""))
        conn.commit()
        conn.close()

        res = usage_stats.aggregate_session(db, self.rules, include_swarm=False)
        # 0.5M * $4.00 + 0.1M * $20.00 = $2.00 + $2.00 = $4.00
        self.assertEqual(res["summary"]["calls"], 1)
        self.assertAlmostEqual(res["summary"]["cost_usd"], 4.00, places=4)
        self.assertEqual(res["by_model"][0]["display_name"], "Claude Opus 5.5 (Medium)")

    def test_cli_multi_account_log_oauth_attribution(self):
        """Even when Desktop is signed into acct_a, CLI sessions signed into acct_b & acct_c via OAuth logs isolate cleanly."""
        now = 1_750_050_000
        app_db = self.app_dir / "10000000-0000-0000-0000-000000000001.db"
        cli_db_b = self.cli_dir / "20000000-0000-0000-0000-000000000002.db"
        cli_db_c = self.cli_dir / "30000000-0000-0000-0000-000000000003.db"
        make_db(app_db, [{"ts": now - 120, "planner": "gemini-4-hydrogen-medium", "in": 1_000_000}])   # $1.50
        make_db(cli_db_b, [{"ts": now - 90, "planner": "gemini-4-neon-high", "in": 1_000_000}])        # $3.00
        make_db(cli_db_c, [{"ts": now - 40, "planner": "gemini-4-carbon-high", "in": 1_000_000}])      # $4.00

        cli_log_dir = self.cli_dir.parent / "log"
        cli_log_dir.mkdir(parents=True, exist_ok=True)
        (cli_log_dir / "cli-20250616_010000.log").write_text(
            "I0616 01:00:01.000 1 server_oauth.go:226] OAuth: authenticated successfully as acct_b@example.com\n"
            "I0616 01:00:02.000 1 server.go:1287] Starting conversation update stream for 20000000-0000-0000-0000-000000000002\n",
            encoding="utf-8",
        )
        (cli_log_dir / "cli-20250616_011000.log").write_text(
            "I0616 01:10:01.000 1 server_oauth.go:221] applyAuthResult: email=acct_c@example.com, authMethod=consumer\n"
            "I0616 01:10:02.000 1 server.go:1901] Sending user message to conversation 30000000-0000-0000-0000-000000000003\n",
            encoding="utf-8",
        )

        # Desktop is currently signed into acct_a@example.com while syncing!
        s = usage_stats.sync_ledger(
            self.app_dir, self.cache_file, self.ledger_file,
            account_email="acct_a@example.com", now_ts=now, extra_dirs=[self.cli_dir],
        )
        emails_tracked = {a["email"]: a["calls"] for a in s["accounts"]}
        self.assertEqual(emails_tracked["acct_a@example.com"], 1)
        self.assertEqual(emails_tracked["acct_b@example.com"], 1)
        self.assertEqual(emails_tracked["acct_c@example.com"], 1)

        ledger = usage_stats.load_ledger(self.ledger_file)
        spec_list = [{"id": "gemini-5h", "pool": "gemini", "duration_sec": 18000, "next_reset_ts": now + 3600, "used_pct": 10.0, "source": "live"}]
        for em, expected_usd, expected_cli in [
            ("acct_a@example.com", 1.50, 0),
            ("acct_b@example.com", 3.00, 1),
            ("acct_c@example.com", 4.00, 1),
        ]:
            q = usage_stats.aggregate_quota_windows(
                self.app_dir, spec_list, self.rules, self.cache_file,
                now_ts=now, ledger=ledger, account_mode="account", account_filter=em, extra_dirs=[self.cli_dir],
            )
            self.assertAlmostEqual(q["windows"]["gemini-5h"]["spent_usd"], expected_usd, places=4)
            self.assertEqual(q["windows"]["gemini-5h"]["cli_calls"], expected_cli)

    def test_family_group_shared_pool_co_rider_estimation(self):
        """Test 2/3/4-person shared pool estimation (symmetric, asymmetric delta, and 0-call learned cap)."""
        now = 1_750_060_000
        db = self.app_dir / "40000000-0000-0000-0000-000000000004.db"
        # Local user spent $3.00 (1M Neon @ $3.00) at now - 200s
        make_db(db, [{"ts": now - 200, "planner": "gemini-4-neon-high", "in": 1_000_000}])

        # 1. Symmetric 2-person sharing: $3.00 local + ~$3.00 co-rider = $6.00 at 30% -> $20.00 pool cap, $7.00/person left
        q_sym = usage_stats.aggregate_quota_windows(
            self.app_dir,
            [{"id": "gemini-5h", "pool": "gemini", "duration_sec": 18000, "party_size": 2,
              "next_reset_ts": now + 7200, "used_pct": 30.0, "source": "live"}],
            self.rules, self.cache_file, now_ts=now,
        )
        w1 = q_sym["windows"]["gemini-5h"]
        self.assertEqual(w1["party_size"], 2)
        self.assertAlmostEqual(w1["spent_usd"], 3.00, places=4)
        self.assertAlmostEqual(w1["peer_est_spent_usd"], 3.00, places=4)
        self.assertAlmostEqual(w1["pool_est_spent_usd"], 6.00, places=4)
        self.assertAlmostEqual(w1["est_total_usd"], 20.00, places=2)
        self.assertAlmostEqual(w1["est_remaining_usd"], 14.00, places=2)
        self.assertAlmostEqual(w1["per_person_remaining_usd"], 7.00, places=2)

        # 2. Asymmetric heavy co-rider before baseline: partner used 22.5% ($4.50) earlier, then local user spent $3.00 (+15% -> 37.5%)
        q_asym = usage_stats.aggregate_quota_windows(
            self.app_dir,
            [{"id": "gemini-5h", "pool": "gemini", "duration_sec": 18000, "party_size": 2,
              "next_reset_ts": now + 7200, "baseline_ts": now - 600, "baseline_pct": 22.5,
              "used_pct": 37.5, "source": "live"}],
            self.rules, self.cache_file, now_ts=now,
        )
        w2 = q_asym["windows"]["gemini-5h"]
        self.assertEqual(w2["est_method"], "delta")
        self.assertAlmostEqual(w2["est_total_usd"], 20.00, places=2)
        self.assertAlmostEqual(w2["peer_est_spent_usd"], 4.50, places=2)
        self.assertAlmostEqual(w2["per_person_remaining_usd"], 6.25, places=2)

        # 3. Zero local calls in current cycle (partner used 25% on another computer), inferred via learned_cap_usd
        q_idle = usage_stats.aggregate_quota_windows(
            self.app_dir,
            [{"id": "claude-5h", "pool": "claude", "duration_sec": 18000, "party_size": 2,
              "learned_cap_usd": 20.00, "next_reset_ts": now + 7200, "used_pct": 25.0, "source": "live"}],
            self.rules, self.cache_file, now_ts=now,
        )
        w3 = q_idle["windows"]["claude-5h"]
        self.assertEqual(w3["est_method"], "learned_cap")
        self.assertEqual(w3["spent_usd"], 0.0)
        self.assertAlmostEqual(w3["peer_est_spent_usd"], 5.00, places=2)
        self.assertAlmostEqual(w3["est_remaining_usd"], 15.00, places=2)
        self.assertAlmostEqual(w3["per_person_remaining_usd"], 7.50, places=2)

        # 4. Independent 5h (party_size=1) vs 1w (party_size=2) + manual_cap_usd on 0% idle 5h window
        q_split = usage_stats.aggregate_quota_windows(
            self.app_dir,
            [
                {"id": "gemini-5h", "pool": "gemini", "duration_sec": 18000, "party_size": 1,
                 "next_reset_ts": now + 7200, "used_pct": 15.0, "source": "live"},
                {"id": "gemini-1w", "pool": "gemini", "duration_sec": 604800, "party_size": 2,
                 "next_reset_ts": now + 86400, "used_pct": 8.0, "source": "live"},
                {"id": "claude-5h", "pool": "claude", "duration_sec": 18000, "party_size": 1,
                 "manual_cap_usd": 22.00, "used_pct": 0.0, "source": "live"},
            ],
            self.rules, self.cache_file, now_ts=now,
        )
        # 5h solo ($3.00 / 15% = $20.00), while 1w 2-person ($6.00 / 8% = $75.00), and idle 0% claude-5h shows $22.00
        self.assertAlmostEqual(q_split["windows"]["gemini-5h"]["est_total_usd"], 20.00, places=2)
        self.assertAlmostEqual(q_split["windows"]["gemini-1w"]["est_total_usd"], 75.00, places=2)
        self.assertEqual(q_split["windows"]["claude-5h"]["est_method"], "manual_cap")
        self.assertAlmostEqual(q_split["windows"]["claude-5h"]["est_total_usd"], 22.00, places=2)
        self.assertAlmostEqual(q_split["windows"]["claude-5h"]["est_remaining_usd"], 22.00, places=2)

    def test_model_fingerprint_pure_vs_hydrogen_dilution(self):
        """Verify pure Neon fingerprint (0% dilution) vs Neon session diluted with Hydrogen turns."""
        now = 1_750_100_000
        pure_db = self.app_dir / "50000000-0000-0000-0000-000000000001.db"
        make_db(pure_db, [
            {"ts": now - 60, "m20_enum": "MODEL_PLACEHOLDER_M532", "resp_model": "gemini-4-neon",
             "display": "Gemini 4 Neon (High)", "enum_id": 1532, "u6": 24, "ttft_s": 6, "stream_s": 4,
             "in": 10_000, "out": 450, "think": 200},
            {"ts": now - 20, "planner": "gemini-4-neon-high", "m20_enum": "MODEL_PLACEHOLDER_M532",
             "resp_model": "gemini-4-neon", "display": "Gemini 4 Neon (High)", "enum_id": 1532, "u6": 24,
             "ttft_s": 5, "stream_s": 5, "in": 12_000, "out": 500, "think": 220},
        ])
        res_pure = usage_stats.aggregate_session(pure_db, self.rules, include_swarm=False)
        fp_pure = res_pure["fingerprint_summary"]
        self.assertEqual(fp_pure["total_calls"], 2)
        self.assertEqual(fp_pure["verified_calls"], 2)
        self.assertEqual(fp_pure["diluted_calls"], 0)
        self.assertEqual(fp_pure["dilution_rate_pct"], 0.0)
        self.assertEqual(res_pure["recent_calls"][0]["fingerprint"]["status"], "verified")
        self.assertAlmostEqual(res_pure["recent_calls"][0]["fingerprint"]["tok_per_sec"], 50.0, places=1)

        # Mixed Neon session: 2 pure Neon turns + 1 silent Hydrogen backend substitution + 1 Orchestrator Hydrogen worker
        mixed_db = self.app_dir / "50000000-0000-0000-0000-000000000002.db"
        make_db(mixed_db, [
            {"ts": now - 90, "m20_enum": "MODEL_PLACEHOLDER_M532", "resp_model": "gemini-4-neon",
             "display": "Gemini 4 Neon (High)", "enum_id": 1532, "u6": 24, "ttft_s": 8, "stream_s": 2,
             "in": 10_000, "out": 400, "think": 180},
            # Requested Neon (#1532), but upstream response_model returned gemini-4-hydrogen (#1526)
            {"ts": now - 60, "m20_enum": "MODEL_PLACEHOLDER_M532", "resp_model": "gemini-4-hydrogen",
             "display": "Gemini 4 Neon (High)", "enum_id": 1526, "u6": 24, "ttft_s": 2, "stream_s": 2,
             "in": 10_000, "out": 400, "think": 20},
            # Orchestrator (Neon) delegating to Hydrogen worker (#1669)
            {"ts": now - 30, "planner": "gemini-pro-orchestrator-neon", "m20_enum": "MODEL_PLACEHOLDER_M669",
             "resp_model": "gemini-4-hydrogen", "display": "Gemini 4 Hydrogen (Orchestrator)", "enum_id": 1669,
             "u7": "bot-worker-1", "ttft_s": 2, "stream_s": 1, "in": 10_000, "out": 360, "think": 0},
            {"ts": now - 10, "planner": "gemini-pro-orchestrator-neon", "m20_enum": "MODEL_PLACEHOLDER_M537",
             "resp_model": "gemini-4-neon", "display": "Orchestrator (Neon)", "enum_id": 1532, "u6": 24,
             "ttft_s": 6, "stream_s": 4, "in": 10_000, "out": 420, "think": 210},
        ])
        res_mix = usage_stats.aggregate_session(mixed_db, self.rules, include_swarm=False)
        fp_mix = res_mix["fingerprint_summary"]
        self.assertEqual(fp_mix["total_calls"], 4)
        # Orchestrator worker (#1669) is expected architecture (`orch_worker`), NOT counted as anomalous dilution!
        self.assertEqual(fp_mix["orch_worker_calls"], 1)
        self.assertTrue(fp_mix["orch_mode_active"])
        self.assertEqual(fp_mix["diluted_calls"], 1)
        self.assertEqual(fp_mix["hydrogen_sub_calls"], 1)
        self.assertAlmostEqual(fp_mix["dilution_rate_pct"], 25.0, places=1)
        self.assertEqual(len(fp_mix["route_items"]), 1)
        # Recent calls are newest-first: idx 3 (pure), idx 2 (orch_worker), idx 1 (downgraded Neon->Hydrogen)
        self.assertEqual(res_mix["recent_calls"][0]["fingerprint"]["status"], "verified")
        self.assertEqual(res_mix["recent_calls"][1]["fingerprint"]["status"], "orch_worker")
        self.assertFalse(res_mix["recent_calls"][1]["fingerprint"]["is_diluted"])
        self.assertFalse(res_mix["recent_calls"][1]["fingerprint"]["is_hydrogen_sub"])
        self.assertEqual(res_mix["recent_calls"][2]["fingerprint"]["status"], "downgraded")
        self.assertTrue(res_mix["recent_calls"][2]["fingerprint"]["is_hydrogen_sub"])
        self.assertEqual(res_mix["recent_calls"][2]["fingerprint"]["requested_family"], "neon")
        self.assertEqual(res_mix["recent_calls"][2]["fingerprint"]["executed_family"], "hydrogen")

    def test_model_fingerprint_trial_and_suspect_speed(self):
        """Verify -trial tag (not counted as dilution) and unverified 0-thinking Hydrogen-speed suspect detection."""
        now = 1_750_120_000
        db = self.app_dir / "50000000-0000-0000-0000-000000000003.db"
        make_db(db, [
            # Argon returning gemini-4-argon-trial -> trial status, not diluted
            {"ts": now - 50, "m20_enum": "MODEL_PLACEHOLDER_M417", "resp_model": "gemini-4-argon-trial",
             "display": "Gemini 4 Argon (High)", "enum_id": 1417, "u7": "bot-a", "ttft_s": 4, "stream_s": 6,
             "in": 8_000, "out": 300, "think": 120},
            # Neon XHigh with stripped resp_model, 0 thinking tokens, and 150 tok/s speed -> suspect
            {"ts": now - 10, "planner": "gemini-4-neon-xhigh", "m20_enum": "MODEL_PLACEHOLDER_M468",
             "resp_model": "", "display": "Gemini 4 Neon (XHigh)", "enum_id": 1468, "u7": "bot-b",
             "ttft_s": 1, "stream_s": 1, "in": 8_000, "out": 300, "think": 0},
        ])
        res = usage_stats.aggregate_session(db, self.rules, include_swarm=False)
        fp = res["fingerprint_summary"]
        self.assertEqual(fp["trial_calls"], 1)
        self.assertEqual(fp["suspect_calls"], 1)
        self.assertEqual(fp["diluted_calls"], 1)
        self.assertAlmostEqual(fp["dilution_rate_pct"], 50.0, places=1)
        self.assertEqual(res["recent_calls"][0]["fingerprint"]["status"], "suspect")
        self.assertEqual(res["recent_calls"][1]["fingerprint"]["status"], "trial")

    def test_same_id_cognitive_degradation_and_signatures(self):
        """Detect same-name silent nerfing (0-think bypass, 3-turn shallow streak, Hydrogen speed, spoofed sig)."""
        now = 1_750_150_000
        tink_sig = f(2, f(1, b"\x01\x58\xd5\x07\x7b" + (b"\xaa" * 80)))
        claude_sig = b"Et8CCpIBCBQQAhgCKkBM" + (b"A" * 110)

        db = self.app_dir / "50000000-0000-0000-0000-000000000004.db"
        make_db(db, [
            # 0: Healthy Carbon turn with genuine Tink thought_signature (40% thinking, 40 tok/s)
            {"ts": now - 120, "m20_enum": "MODEL_PLACEHOLDER_M427", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "u6": 24, "ttft_s": 10, "stream_s": 10,
             "in": 10_000, "out": 800, "think": 320, "sig_blob": tink_sig},
            # 1: Same-ID silent 0-thinking bypass (still claims gemini-4-carbon, but 0 thinking on 500 output!)
            {"ts": now - 90, "m20_enum": "MODEL_PLACEHOLDER_M427", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "u6": 24, "ttft_s": 5, "stream_s": 5,
             "in": 10_000, "out": 500, "think": 0, "sig_blob": tink_sig},
            # 2: Same-ID Hydrogen-speed weight swap (still claims gemini-4-carbon, 180 tok/s over 3s!)
            {"ts": now - 60, "m20_enum": "MODEL_PLACEHOLDER_M427", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "u6": 24, "ttft_s": 1, "stream_s": 2,
             "in": 10_000, "out": 540, "think": 60, "sig_blob": tink_sig},
            # 3: Spoofed Claude Opus turn carrying a Gemini Tink signature -> sig_mismatch!
            {"ts": now - 30, "planner": "claude-opus-4-6-thinking", "resp_model": "claude-opus-4-6-thinking",
             "display": "Claude Opus 4.6 (Thinking)", "enum_id": 1026, "u6": 26, "ttft_s": 6, "stream_s": 6,
             "in": 10_000, "out": 360, "think": 150, "sig_blob": tink_sig},
            # 4: Genuine Claude Opus turn with Anthropic signature -> verified + sig_verified
            {"ts": now - 10, "planner": "claude-opus-4-6-thinking", "resp_model": "claude-opus-4-6-thinking",
             "display": "Claude Opus 4.6 (Thinking)", "enum_id": 1026, "u6": 26, "ttft_s": 8, "stream_s": 6,
             "in": 10_000, "out": 350, "think": 140, "sig_blob": claude_sig},
        ])
        res = usage_stats.aggregate_session(db, self.rules, include_swarm=False)
        fp = res["fingerprint_summary"]
        self.assertEqual(fp["total_calls"], 5)
        self.assertEqual(fp["verified_calls"], 2)
        self.assertEqual(fp["sig_verified_calls"], 4)  # 3 Carbon w/ Tink + 1 Opus w/ Claude
        self.assertEqual(fp["throttled_calls"], 1)
        self.assertEqual(fp["speed_anomaly_calls"], 1)
        self.assertEqual(fp["sig_mismatch_calls"], 1)
        self.assertEqual(fp["suspect_calls"], 3)
        self.assertAlmostEqual(fp["dilution_rate_pct"], 60.0, places=1)

        by_idx = {c["idx"]: c["fingerprint"] for c in res["recent_calls"]}
        self.assertEqual(by_idx[0]["status"], "verified")
        self.assertTrue(by_idx[0]["sig_verified"])
        self.assertIn("zero_think", by_idx[1]["reasons"])
        self.assertIn("hydrogen_speed", by_idx[2]["reasons"])
        self.assertIn("sig_mismatch", by_idx[3]["reasons"])
        self.assertEqual(by_idx[4]["status"], "verified")
        self.assertEqual(by_idx[4]["sig_kind"], "anthropic")

        # Test 3-turn rolling shallow-thinking streak (<3% and <25 think tokens on >=300 out_tokens)
        streak_db = self.app_dir / "50000000-0000-0000-0000-000000000005.db"
        make_db(streak_db, [
            {"ts": now - 80, "m20_enum": "MODEL_PLACEHOLDER_M532", "resp_model": "gemini-4-neon",
             "display": "Gemini 4 Neon (High)", "enum_id": 1532, "u6": 24, "ttft_s": 6, "stream_s": 4,
             "in": 8_000, "out": 500, "think": 250},
            {"ts": now - 60, "m20_enum": "MODEL_PLACEHOLDER_M532", "resp_model": "gemini-4-neon",
             "display": "Gemini 4 Neon (High)", "enum_id": 1532, "u6": 24, "ttft_s": 5, "stream_s": 5,
             "in": 8_000, "out": 600, "think": 8},
            {"ts": now - 40, "m20_enum": "MODEL_PLACEHOLDER_M532", "resp_model": "gemini-4-neon",
             "display": "Gemini 4 Neon (High)", "enum_id": 1532, "u6": 24, "ttft_s": 5, "stream_s": 5,
             "in": 8_000, "out": 600, "think": 10},
            {"ts": now - 20, "m20_enum": "MODEL_PLACEHOLDER_M532", "resp_model": "gemini-4-neon",
             "display": "Gemini 4 Neon (High)", "enum_id": 1532, "u6": 24, "ttft_s": 5, "stream_s": 5,
             "in": 8_000, "out": 600, "think": 9},
        ])
        res_st = usage_stats.aggregate_session(streak_db, self.rules, include_swarm=False)
        self.assertEqual(res_st["fingerprint_summary"]["throttled_calls"], 3)
        self.assertEqual(res_st["fingerprint_summary"]["suspect_calls"], 3)

    def test_quota_burn_multiplier_bug_and_session_billing_anomalies(self):
        """Detect cache-busting spikes, 0-output billed calls, rapid retries, and 2x-6x server quota drain bugs."""
        now = 1_750_200_000
        bill_db = self.app_dir / "60000000-0000-0000-0000-000000000001.db"
        make_db(bill_db, [
            # 0: Initial 40k context turn
            {"ts": now - 120, "planner": "gemini-4-carbon-high", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "in": 40_000, "cr": 0, "out": 500, "think": 200},
            # 1: Healthy cached continuation turn (90% hit)
            {"ts": now - 90, "planner": "gemini-4-carbon-high", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "in": 5_000, "cr": 45_000, "out": 400, "think": 150},
            # 2: Cache-busted continuation turn (50k uncached input, 0 cache hit!)
            {"ts": now - 50, "planner": "gemini-4-carbon-high", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "in": 52_000, "cr": 0, "out": 300, "think": 120},
            # 3: Empty 0-output timeout that still billed 55k tokens
            {"ts": now - 20, "planner": "gemini-4-carbon-high", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "in": 5_000, "cr": 50_000, "out": 0, "think": 0},
            # 4: Rapid retry 2 seconds later after 0-output turn
            {"ts": now - 18, "planner": "gemini-4-carbon-high", "resp_model": "gemini-4-carbon",
             "display": "Gemini 4 Carbon (High)", "enum_id": 1427, "in": 5_000, "cr": 50_000, "out": 450, "think": 180},
        ])
        res = usage_stats.aggregate_session(bill_db, self.rules, include_swarm=False)
        bd = res["billing_diagnostics"]
        self.assertEqual(bd["cache_bust_calls"], 1)
        self.assertEqual(len(bd["cache_bust_items"]), 1)
        self.assertGreater(bd["cache_bust_items"][0]["extra_usd"], 0.10)
        self.assertGreater(bd["cache_bust_extra_usd"], 0.10)
        self.assertEqual(bd["empty_billed_calls"], 1)
        self.assertEqual(bd["rapid_retry_calls"], 1)
        self.assertEqual(len(bd["empty_retry_items"]), 2)
        self.assertEqual(bd["anomaly_calls"], 3)

        # Server quota drain multiplier test:
        # Clear previous test DBs or use dedicated account ledger filter so only drain_db is counted.
        drain_db = self.app_dir / "60000000-0000-0000-0000-000000000002.db"
        # 1M cached Carbon ($0.20) + 200k uncached Carbon ($0.80) = $1.00 actual cost, $3.80 cache savings ($4.80 uncached equiv)
        make_db(drain_db, [
            {"ts": now - 60, "planner": "gemini-4-carbon-high", "in": 200_000, "cr": 1_000_000, "out": 0},
        ])
        ledger = {
            "version": 1,
            "accounts": {"user_drain@example.com": {"email": "user_drain@example.com"}},
            "events": {"60000000-0000-0000-0000-000000000002:0": "user_drain@example.com"},
        }
        # Normal reference cap = $20.00, yet $1.00 spend drained 24% -> observed_cap = $4.17 -> 4.8x spike (matches $4.80 uncached!)
        q_spike = usage_stats.aggregate_quota_windows(
            self.app_dir,
            [{"id": "gemini-5h", "pool": "gemini", "duration_sec": 18000, "party_size": 1,
              "learned_cap_usd": 20.00, "next_reset_ts": now + 10000, "used_pct": 24.0, "source": "live"}],
            self.rules, self.cache_file, now_ts=now,
            ledger=ledger, account_mode="account", account_filter="user_drain@example.com",
        )
        w_sp = q_spike["windows"]["gemini-5h"]
        self.assertEqual(w_sp["burn_status"], "spike")
        self.assertAlmostEqual(w_sp["burn_multiplier"], 4.80, places=1)
        self.assertTrue(w_sp["suspect_uncached_billing"])

    def test_lm_detector_sample_extraction_and_decode_throughput(self):
        """Ported Ikaleio/lm-detector number run parser, DB challenge extraction, and pure decode tok/s."""
        # 1. `parse_lmd_numbers` splits runs when separated by letters, keeps longest 1..355 run
        mixed = "共 300 个 1 到 355 整数如下: 47, 203, 999, 12, 289, 156, 84 end 1, 2, 3"
        self.assertEqual(usage_stats.parse_lmd_numbers(mixed), [47, 203, 12, 289, 156, 84])

        # 2. Auto-extract challenge replies from conversation DB + pure visible decode speed
        now = 1_750_300_000
        seq_295 = ", ".join(str(((i * 73 + 19) % 355) + 1) for i in range(295))
        lmd_db = self.app_dir / "70000000-0000-0000-0000-000000000001.db"
        make_db(
            lmd_db,
            [
                {
                    "ts": now - 30,
                    "planner": "gemini-4-neon-high",
                    "resp_model": "gemini-4-neon",
                    "display": "Gemini 4 Neon (High)",
                    "enum_id": 1532,
                    "in": 3_000,
                    "out": 1_200,
                    "think": 600,
                    "ttft_s": 8,
                    "stream_s": 5,
                    "reply_text": seq_295,
                },
            ],
            title="请逐项选择 295 个 1 到 355（含端点）的整数。",
        )
        res = usage_stats.aggregate_session(lmd_db, self.rules, include_swarm=False)
        samples = res["lmd_samples"]
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["expected_count"], 295)
        self.assertEqual(samples[0]["parsed_count"], 295)
        self.assertEqual(samples[0]["claimed_family"], "neon")

        # Pure streaming decode speed: (1200 - 600) visible tokens / 5s = 120.0 tok/s, while overall tok/s = 1200 / 13s = 92.3
        fp = res["recent_calls"][0]["fingerprint"]
        self.assertAlmostEqual(fp["decode_tok_per_sec"], 120.0, places=1)
        self.assertAlmostEqual(fp["tok_per_sec"], 92.3, places=1)
        self.assertAlmostEqual(res["fingerprint_summary"]["avg_decode_tok_per_sec"], 120.0, places=1)

    def test_per_account_fingerprint_diagnostics_lmd_isolation_and_ultra_plan(self):
        """Verify per-account cross-session degradation isolation, lmd sample filtering, and Ultra tier labeling."""
        now = 1_750_400_000
        seq_300 = ", ".join(str(((i * 67 + 11) % 355) + 1) for i in range(300))
        db_a = self.app_dir / "80000000-0000-0000-0000-000000000001.db"
        db_b = self.app_dir / "80000000-0000-0000-0000-000000000002.db"
        # Account A: clean Carbon call + blind-test sample
        make_db(
            db_a,
            [{
                "ts": now - 120,
                "planner": "gemini-4-carbon-high",
                "resp_model": "gemini-4-carbon",
                "display": "Gemini 4 Carbon (High)",
                "enum_id": 1427,
                "in": 10_000,
                "out": 1_000,
                "think": 500,
                "sig_blob": f(2, f(1, b"\x01\x58\xd5\x07\x7b" + (b"\xaa" * 80))),
                "reply_text": seq_300,
            }],
            title="请逐项选择 300 个 1 到 355（含端点）的整数。",
        )
        # Account B: downgraded Neon -> Hydrogen call (100% dilution)
        make_db(
            db_b,
            [{
                "ts": now - 60,
                "planner": "gemini-4-neon-high",
                "resp_model": "gemini-4-hydrogen",
                "display": "Gemini 4 Neon (High)",
                "enum_id": 1525,
                "in": 10_000,
                "out": 600,
                "think": 100,
            }],
            title="Account B Chat",
        )
        ledger = {
            "version": 1,
            "initialized_at": now - 1000,
            "accounts": {
                "ultra@example.com": {"email": "ultra@example.com", "name": "Ultra User", "alias": "主力", "plan": "Pro", "tier": "Google AI Ultra"},
                "pro@example.com": {"email": "pro@example.com", "name": "Pro User", "alias": "副号", "plan": "Pro", "tier": "Google AI Pro"},
            },
            "events": {
                "80000000-0000-0000-0000-000000000001:0": "ultra@example.com",
                "80000000-0000-0000-0000-000000000002:0": "pro@example.com",
            },
        }
        # 1. Google AI Ultra tier normalizes displayed plan to "Ultra" instead of "Pro"
        lsum = usage_stats.summarize_ledger(ledger, "ultra@example.com")
        plans = {a["email"]: a["plan"] for a in lsum["accounts"]}
        self.assertEqual(plans["ultra@example.com"], "Ultra")
        self.assertEqual(plans["pro@example.com"], "Pro")

        # 2. extract_lmd_samples isolates by account
        sess_a_ok = usage_stats.aggregate_session(
            db_a, self.rules, include_swarm=False, ledger=ledger,
            account_mode="account", account_filter="ultra@example.com",
        )
        sess_a_other = usage_stats.aggregate_session(
            db_a, self.rules, include_swarm=False, ledger=ledger,
            account_mode="account", account_filter="pro@example.com",
        )
        self.assertEqual(len(sess_a_ok["lmd_samples"]), 1)
        self.assertEqual(sess_a_ok["lmd_samples"][0]["account"], "ultra@example.com")
        self.assertEqual(len(sess_a_other["lmd_samples"]), 0)

        # 3. aggregate_fingerprints isolates Account A (0% dilution) vs Account B (100% dilution) and emits by_account leaderboard
        fp_cache = self.cache_file.parent / "fp-cache.json"
        fp_a = usage_stats.aggregate_fingerprints(
            self.app_dir, "all", None, None, self.rules, fp_cache,
            ledger=ledger, account_mode="account", account_filter="ultra@example.com",
        )
        fp_b = usage_stats.aggregate_fingerprints(
            self.app_dir, "all", None, None, self.rules, fp_cache,
            ledger=ledger, account_mode="account", account_filter="pro@example.com",
        )
        fp_all = usage_stats.aggregate_fingerprints(
            self.app_dir, "all", None, None, self.rules, fp_cache,
            ledger=ledger, account_mode="combined",
        )
        self.assertEqual(fp_a["summary"]["calls"], 1)
        self.assertEqual(fp_a["fingerprint_summary"]["dilution_rate_pct"], 0.0)
        self.assertEqual(fp_a["fingerprint_summary"]["sig_verified_calls"], 1)
        self.assertEqual(fp_b["summary"]["calls"], 1)
        self.assertEqual(fp_b["fingerprint_summary"]["dilution_rate_pct"], 100.0)
        self.assertEqual(fp_b["fingerprint_summary"]["downgraded_calls"], 1)
        self.assertEqual(len(fp_all["by_account"]), 2)
        by_acc_map = {x["account"]: x for x in fp_all["by_account"]}
        self.assertEqual(by_acc_map["ultra@example.com"]["plan"], "Ultra")
        self.assertEqual(by_acc_map["ultra@example.com"]["dilution_rate_pct"], 0.0)
        self.assertEqual(by_acc_map["pro@example.com"]["dilution_rate_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
