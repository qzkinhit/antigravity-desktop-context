#!/usr/bin/env python3
"""Token metering, cache hit analytics, and USD cost estimation for Antigravity 2.0.

Reads `gen_metadata` and `steps` tables from Antigravity conversation SQLite databases
(read-only) to compute both current-session and multi-conversation historical usage.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

from context_report import Msg, STEP_USER_INPUT, model_label, read_varint

# Default USD pricing per 1,000,000 tokens.
# Matched by lowercase prefix (longest/first specific match wins).
# Users can override or add rules via pricing.json in the sidecar data directory.
DEFAULT_PRICING: list[dict] = [
    {"prefix": "gemini-4-carbon", "label": "Gemini 4 Carbon", "input": 4.00, "cache_read": 0.20, "cache_write": 0.0, "output": 20.00},
    {"prefix": "gemini-pro-orchestrator-neon", "label": "Orchestrator (Neon)", "input": 3.00, "cache_read": 0.15, "cache_write": 0.0, "output": 15.00},
    {"prefix": "orchestrator-neon", "label": "Orchestrator (Neon)", "input": 3.00, "cache_read": 0.15, "cache_write": 0.0, "output": 15.00},
    {"prefix": "gemini-pro-orchestrator-argon", "label": "Orchestrator (Argon)", "input": 2.00, "cache_read": 0.10, "cache_write": 0.0, "output": 10.00},
    {"prefix": "orchestrator-argon", "label": "Orchestrator (Argon)", "input": 2.00, "cache_read": 0.10, "cache_write": 0.0, "output": 10.00},
    {"prefix": "gemini-pro-orchestrator", "label": "Orchestrator (Carbon)", "input": 4.00, "cache_read": 0.20, "cache_write": 0.0, "output": 20.00},
    {"prefix": "orchestrator-carbon", "label": "Orchestrator (Carbon)", "input": 4.00, "cache_read": 0.20, "cache_write": 0.0, "output": 20.00},
    {"prefix": "orchestrator", "label": "Orchestrator", "input": 3.00, "cache_read": 0.15, "cache_write": 0.0, "output": 15.00},
    {"prefix": "gemini-flash-worker", "label": "Gemini 4 Hydrogen (Worker)", "input": 1.50, "cache_read": 0.075, "cache_write": 0.0, "output": 7.50},
    {"prefix": "gemini-4-neon", "label": "Gemini 4 Neon", "input": 3.00, "cache_read": 0.15, "cache_write": 0.0, "output": 15.00},
    {"prefix": "gemini-4-argon", "label": "Gemini 4 Argon", "input": 2.00, "cache_read": 0.10, "cache_write": 0.0, "output": 10.00},
    {"prefix": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen", "input": 1.50, "cache_read": 0.075, "cache_write": 0.0, "output": 7.50},
    {"prefix": "gemini-3.8-flash", "label": "Gemini 3.8 Flash", "input": 0.75, "cache_read": 0.0375, "cache_write": 0.0, "output": 3.75},
    {"prefix": "gemini-3.5-flash-lite", "label": "Gemini 3.5 Flash Lite", "input": 0.10, "cache_read": 0.01, "cache_write": 0.0, "output": 0.40},
    {"prefix": "gemini-3.1-flash-lite", "label": "Gemini 3.1 Flash Lite", "input": 0.10, "cache_read": 0.01, "cache_write": 0.0, "output": 0.40},
    {"prefix": "gemini-2.5-flash-lite", "label": "Gemini 2.5 Flash Lite", "input": 0.10, "cache_read": 0.01, "cache_write": 0.0, "output": 0.40},
    {"prefix": "gemini-3.1-pro", "label": "Gemini 3.1 Pro", "input": 2.00, "cache_read": 0.20, "cache_write": 0.0, "output": 12.00},
    {"prefix": "gemini-3-pro", "label": "Gemini 3 Pro", "input": 2.00, "cache_read": 0.20, "cache_write": 0.0, "output": 12.00},
    {"prefix": "gemini-2.5-pro", "label": "Gemini 2.5 Pro", "input": 1.25, "cache_read": 0.125, "cache_write": 0.0, "output": 10.00},
    {"prefix": "gemini-3-flash", "label": "Gemini 3 Flash", "input": 0.30, "cache_read": 0.03, "cache_write": 0.0, "output": 2.50},
    {"prefix": "gemini-2.5-flash", "label": "Gemini 2.5 Flash", "input": 0.30, "cache_read": 0.03, "cache_write": 0.0, "output": 2.50},
    {"prefix": "gemini-", "label": "Gemini (Other)", "input": 1.50, "cache_read": 0.075, "cache_write": 0.0, "output": 7.50},
    {"prefix": "claude-opus-5", "label": "Claude Opus 5.5", "input": 4.00, "cache_read": 0.20, "cache_write": 5.00, "output": 20.00},
    {"prefix": "claude-sonnet-5", "label": "Claude Sonnet 5.5", "input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "output": 10.00},
    {"prefix": "claude-opus-4", "label": "Claude Opus 4.x", "input": 15.00, "cache_read": 1.50, "cache_write": 18.75, "output": 75.00},
    {"prefix": "claude-sonnet-4", "label": "Claude Sonnet 4.x", "input": 3.00, "cache_read": 0.30, "cache_write": 3.75, "output": 15.00},
    {"prefix": "claude-haiku-4", "label": "Claude Haiku 4.x", "input": 0.80, "cache_read": 0.08, "cache_write": 1.00, "output": 4.00},
    {"prefix": "claude-3-5-sonnet", "label": "Claude 3.5 Sonnet", "input": 3.00, "cache_read": 0.30, "cache_write": 3.75, "output": 15.00},
    {"prefix": "claude-3-5-haiku", "label": "Claude 3.5 Haiku", "input": 0.80, "cache_read": 0.08, "cache_write": 1.00, "output": 4.00},
    {"prefix": "claude-", "label": "Claude (Other)", "input": 2.00, "cache_read": 0.10, "cache_write": 2.50, "output": 10.00},
    {"prefix": "gpt-oss-", "label": "GPT-OSS", "input": 0.15, "cache_read": 0.075, "cache_write": 0.0, "output": 0.60},
    {"prefix": "gpt-5", "label": "GPT-5", "input": 1.25, "cache_read": 0.125, "cache_write": 0.0, "output": 10.00},
    {"prefix": "gpt-4o", "label": "GPT-4o", "input": 2.50, "cache_read": 1.25, "cache_write": 0.0, "output": 10.00},
    {"prefix": "default", "label": "Default Fallback", "input": 1.50, "cache_read": 0.075, "cache_write": 0.0, "output": 7.50},
]

CACHE_SCHEMA_VERSION = 2
FP_CACHE_SCHEMA_VERSION = 1
LEDGER_SCHEMA_VERSION = 1
UNASSIGNED_ACCOUNT = "__unassigned__"
STEP_FALLBACK_IDX_OFFSET = 1_000_000

# Built-in fallback map for internal Antigravity model enums & placeholder IDs
# when live model-catalog.json is unavailable or offline.
BUILTIN_MODEL_ALIASES: dict[str, tuple[str, str]] = {
    "1018": ("gemini-3-flash", "Gemini 3 Flash"),
    "model_placeholder_m18": ("gemini-3-flash", "Gemini 3 Flash"),
    "1019": ("tab_flash_lite_preview", "Gemini Flash Lite (Preview)"),
    "model_placeholder_m19": ("tab_flash_lite_preview", "Gemini Flash Lite (Preview)"),
    "1021": ("gemini-3.1-flash-image", "Gemini 3.1 Flash Image"),
    "model_placeholder_m21": ("gemini-3.1-flash-image", "Gemini 3.1 Flash Image"),
    "1026": ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"),
    "model_placeholder_m26": ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"),
    "model_claude_4_6_opus_thinking": ("claude-opus-4-6-thinking", "Claude Opus 4.6 (Thinking)"),
    "1028": ("tab_jump_flash_lite_preview", "Gemini Flash Lite (Preview)"),
    "model_placeholder_m28": ("tab_jump_flash_lite_preview", "Gemini Flash Lite (Preview)"),
    "1050": ("gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite"),
    "model_placeholder_m50": ("gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite"),
    "1198": ("gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite"),
    "model_placeholder_m198": ("gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite"),
    "1318": ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    "model_placeholder_m318": ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    "1319": ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    "model_placeholder_m319": ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    "1320": ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
    "model_placeholder_m320": ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
    "1322": ("gemini-3.8-flash-tiered", "Gemini 3.8 Flash (Tiered)"),
    "model_placeholder_m322": ("gemini-3.8-flash-tiered", "Gemini 3.8 Flash (Tiered)"),
    "1400": ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    "model_placeholder_m400": ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    "1401": ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    "model_placeholder_m401": ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    "1402": ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    "model_placeholder_m402": ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    "1403": ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    "model_placeholder_m403": ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    "1404": ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    "model_placeholder_m404": ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    "1405": ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    "model_placeholder_m405": ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    "1417": ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
    "model_placeholder_m417": ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
    "1418": ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
    "model_placeholder_m418": ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
    "1419": ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
    "model_placeholder_m419": ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
    "1427": ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    "model_placeholder_m427": ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    "1437": ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    "model_placeholder_m437": ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    "1438": ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
    "model_placeholder_m438": ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
    "1464": ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    "model_placeholder_m464": ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    "1468": ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    "model_placeholder_m468": ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    "1525": ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    "model_placeholder_m525": ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    "1526": ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    "model_placeholder_m526": ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    "1527": ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
    "model_placeholder_m527": ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
    "1528": ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    "model_placeholder_m528": ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    "1530": ("gemini-4-hydrogen-tiered-high", "Gemini 4 Hydrogen (High)"),
    "model_placeholder_m530": ("gemini-4-hydrogen-tiered-high", "Gemini 4 Hydrogen (High)"),
    "1531": ("gemini-4-hydrogen-tiered-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    "model_placeholder_m531": ("gemini-4-hydrogen-tiered-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    "1532": ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    "model_placeholder_m532": ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    "1533": ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
    "model_placeholder_m533": ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
    "1534": ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
    "model_placeholder_m534": ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
    "1535": ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    "model_placeholder_m535": ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    "1536": ("gemini-4-neon", "Gemini 4 Neon"),
    "model_placeholder_m536": ("gemini-4-neon", "Gemini 4 Neon"),
    "1537": ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    "model_placeholder_m537": ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    "1578": ("gemini-4-hydrogen-sonar", "Gemini 4 Hydrogen (Sonar)"),
    "model_placeholder_m578": ("gemini-4-hydrogen-sonar", "Gemini 4 Hydrogen (Sonar)"),
    "1667": ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    "model_placeholder_m667": ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    "1668": ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
    "model_placeholder_m668": ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
    "1669": ("gemini-flash-worker-agy", "Gemini 4 Hydrogen (Orchestrator)"),
    "model_placeholder_m669": ("gemini-flash-worker-agy", "Gemini 4 Hydrogen (Orchestrator)"),
    "1670": ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    "model_placeholder_m670": ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    "1681": ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
    "model_placeholder_m681": ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
    "model_openai_gpt_oss_120b_medium": ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
    "gpt-oss-120b-maas": ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
    "openai/gpt-oss-120b-maas": ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
}

PROVIDER_PREFIX_RE = re.compile(
    r"^(?:publishers/[a-z0-9_-]+/models/|vertex_ai/|models/|anthropic/|anthropic\.|openai/|google/)",
    re.I,
)


def load_model_catalog(catalog_file: str | Path | None) -> dict[str, tuple[str, str]]:
    """Load alias -> (canonical_slug, display_name) from model-catalog.json."""
    aliases = dict(BUILTIN_MODEL_ALIASES)
    if not catalog_file:
        return aliases
    path = Path(catalog_file)
    if not path.is_file():
        return aliases
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return aliases
    if not isinstance(raw, dict):
        return aliases

    raw_aliases = raw.get("__aliases")
    if isinstance(raw_aliases, dict):
        for k, v in raw_aliases.items():
            if isinstance(v, dict) and v.get("id"):
                aliases[str(k).strip().lower()] = (str(v["id"]), str(v.get("displayName") or ""))

    for mid, info in raw.items():
        if mid == "__aliases" or not isinstance(info, dict):
            continue
        disp = str(info.get("displayName") or "")
        aliases[mid.strip().lower()] = (mid, disp)
        menum = str(info.get("model") or "").strip().lower()
        if menum:
            aliases.setdefault(menum, (mid, disp))
            m_ph = re.match(r"^model_placeholder_m(\d+)$", menum)
            if m_ph:
                aliases.setdefault(str(1000 + int(m_ph.group(1))), (mid, disp))
        vid = str(info.get("vertexModelId") or "").strip().lower()
        if vid:
            aliases.setdefault(vid, (mid, disp))
            aliases.setdefault(re.sub(r"@.*$", "", vid), (mid, disp))
    return aliases


def normalize_model_slug(raw_slug: str, aliases: dict[str, tuple[str, str]] | None = None) -> str:
    """Canonicalize Vertex/provider/placeholder model identifiers into clean slugs."""
    s = (raw_slug or "").strip().lower()
    if not s:
        return ""
    lookup = aliases if aliases is not None else BUILTIN_MODEL_ALIASES
    if s in lookup:
        return lookup[s][0]
    s = PROVIDER_PREFIX_RE.sub("", s)
    s = re.sub(r"@.*$", "", s)
    if s in lookup:
        return lookup[s][0]
    if s.endswith("-maas"):
        s = s[:-5]
    if s.startswith("model_openai_gpt_oss_"):
        s = "gpt-oss-" + s[len("model_openai_gpt_oss_"):].replace("_", "-")
    elif s.startswith("model_claude_"):
        rest = s[len("model_claude_"):].replace("_", "-")
        s = "claude-" + rest
    elif re.match(r"^(?:opus|sonnet|haiku)-\d", s):
        s = "claude-" + s
    return s


def resolve_model_identity(
    planner_slug: str,
    resp_model: str,
    display_name: str,
    enum_id: int = 0,
    aliases: dict[str, tuple[str, str]] | None = None,
) -> tuple[str, str]:
    """Resolve (canonical_slug, display_name) across planner, response_model, display_name, and usage enum."""
    lookup = aliases if aliases is not None else BUILTIN_MODEL_ALIASES
    enum_key = str(enum_id) if enum_id > 0 else ""

    # In Orchestrator sessions, planner_slug stays on the orchestrator wrapper while
    # resp_model / enum_id / display_name records the actual model executing the turn.
    if resp_model and ("orchestrator" in (planner_slug or "").lower() or not planner_slug):
        raw_slug = resp_model
    else:
        raw_slug = planner_slug or resp_model or ""

    slug = normalize_model_slug(raw_slug, lookup)
    disp = (display_name or "").strip()

    # If raw_slug was empty or an unresolved placeholder, consult enum_id and display_name
    if (not slug or slug.startswith("model_placeholder_")) and enum_key in lookup:
        cat_slug, cat_disp = lookup[enum_key]
        slug = cat_slug
        if not disp:
            disp = cat_disp

    if not slug or slug.startswith("model_placeholder_"):
        from_disp = normalize_model_slug(slug_from_display(disp), lookup)
        if from_disp:
            slug = from_disp

    if not disp:
        if raw_slug.strip().lower() in lookup and lookup[raw_slug.strip().lower()][1]:
            disp = lookup[raw_slug.strip().lower()][1]
        elif slug in lookup and lookup[slug][1]:
            disp = lookup[slug][1]
        elif enum_key in lookup and lookup[enum_key][1]:
            disp = lookup[enum_key][1]
        else:
            disp = model_label(slug) if slug else "Unknown Model"

    return slug, disp


# --- account ledger ----------------------------------------------------------


def display_plan_name(plan: str | None, tier: str | None) -> str:
    t = (tier or "").strip()
    p = (plan or "").strip()
    if "ultra" in t.lower():
        return "Ultra"
    if "pro" in t.lower() and not p:
        return "Pro"
    return p or t


def norm_account(email: str | None) -> str:
    s = (email or "").strip().lower()
    return s if s else UNASSIGNED_ACCOUNT


def load_ledger(ledger_path: Path | None) -> dict:
    empty = {
        "version": LEDGER_SCHEMA_VERSION,
        "initialized_at": 0,
        "accounts": {},
        "events": {},
        "snapshots": {},
        "family_groups": {},
    }
    if not ledger_path or not ledger_path.is_file():
        return empty
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == LEDGER_SCHEMA_VERSION:
            data.setdefault("initialized_at", 0)
            data.setdefault("accounts", {})
            data.setdefault("events", {})
            data.setdefault("snapshots", {})
            if not isinstance(data.get("family_groups"), dict):
                data["family_groups"] = {}
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return empty


def save_ledger(ledger_path: Path | None, ledger: dict) -> None:
    if not ledger_path:
        return
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(ledger_path) + ".tmp")
        tmp.write_text(json.dumps(ledger, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, ledger_path)
    except OSError:
        pass


def event_account(ledger: dict | None, conv_id: str, gen_idx: int) -> str:
    if not ledger:
        return UNASSIGNED_ACCOUNT
    events_map = ledger.get("events")
    if not isinstance(events_map, dict):
        return UNASSIGNED_ACCOUNT
    return events_map.get(f"{conv_id}:{gen_idx}") or UNASSIGNED_ACCOUNT


def resolve_account_filter_set(
    ledger: dict | None,
    account_mode: str,
    account_filter: str | None,
) -> set[str] | None:
    """Return allowed lowercase account keys for `account` mode (supporting `family:<gid>`), or None for all."""
    if account_mode != "account":
        return None
    f = (account_filter or "").strip().lower()
    if not f or f == "all":
        return None
    if f.startswith("family:"):
        gid = f.split(":", 1)[1]
        fg_map = (ledger.get("family_groups") or {}) if isinstance(ledger, dict) else {}
        grp = fg_map.get(gid) if isinstance(fg_map, dict) else None
        if isinstance(grp, dict):
            members = [str(m).strip().lower() for m in (grp.get("members") or []) if str(m).strip()]
            if members:
                return set(members)
        return set()
    if "," in f:
        return {part.strip() for part in f.split(",") if part.strip()}
    return {f}


def matches_account_filter(
    ev_acc: str,
    account_mode: str,
    account_filter: str | None,
    allowed_set: set[str] | None = None,
) -> bool:
    if account_mode != "account":
        return True
    if allowed_set is not None:
        return ev_acc in allowed_set
    if not account_filter or account_filter == "all":
        return True
    return ev_acc == account_filter.strip().lower()


def collect_db_sources(conv_dir: Path, extra_dirs: list[Path] | None = None) -> list[tuple[str, str, Path]]:
    """Return list of (cache_key, source_tag, db_path) across primary and optional extra conversation dirs."""
    out: list[tuple[str, str, Path]] = []
    if conv_dir.is_dir():
        for p in sorted(conv_dir.glob("*.db")):
            out.append((p.name, "app", p))
    for idx, ed in enumerate(extra_dirs or []):
        if not ed.is_dir() or ed.resolve() == conv_dir.resolve():
            continue
        tag = "cli" if "cli" in ed.parent.name.lower() or "cli" in ed.name.lower() else f"ext{idx + 1}"
        for p in sorted(ed.glob("*.db")):
            out.append((f"{tag}:{p.name}", tag, p))
    return out


def set_account_alias(ledger_path: Path | None, email: str, alias: str) -> dict:
    target = (email or "").strip().lower()
    ledger = load_ledger(ledger_path)
    if target:
        accs = ledger["accounts"]
        now = int(datetime.now().timestamp())
        prev = accs.get(target)
        if not isinstance(prev, dict):
            prev = {"email": target, "name": "", "alias": "", "plan": "", "tier": "", "first_seen": now, "last_seen": now}
            accs[target] = prev
        prev["alias"] = (alias or "").strip()[:40]
        save_ledger(ledger_path, ledger)
    return summarize_ledger(ledger, target)


CLI_OAUTH_RE = re.compile(
    r"applyAuthResult:\s*email=([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+)"
    r"|authenticated successfully as\s+([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+)"
)
CLI_UUID_STR_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
CLI_LOG_NAME_RE = re.compile(r"^cli-(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})\.log$")


def scan_cli_auth_logs(extra_dirs: list[Path] | None, known_cli_ids: set[str]) -> dict:
    """Parse `antigravity-cli/log/cli-*.log` to map CLI conversations & time spans to their true OAuth account."""
    conv_spans: dict[str, list[tuple[int, int, str]]] = {}
    proc_spans: list[tuple[int, int, str]] = []
    discovered_emails: dict[str, int] = {}
    latest_email = ""
    latest_ts = 0

    for ed in extra_dirs or []:
        log_dir = ed.parent / "log"
        if not log_dir.is_dir():
            continue
        for lp in sorted(log_dir.glob("cli-*.log")):
            try:
                st = lp.stat()
                if st.st_size > 8_000_000:
                    continue
                txt = lp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue

            emails = [
                (m.group(1) or m.group(2) or "").strip().lower()
                for m in CLI_OAUTH_RE.finditer(txt)
            ]
            emails = [e for e in emails if e]
            if not emails:
                continue
            em = emails[-1]

            fm = CLI_LOG_NAME_RE.match(lp.name)
            if fm:
                try:
                    start_ts = int(datetime(*[int(x) for x in fm.groups()]).timestamp())
                except ValueError:
                    start_ts = int(st.st_mtime)
            else:
                start_ts = int(st.st_mtime)
            end_ts = max(start_ts, int(st.st_mtime))

            proc_spans.append((start_ts, end_ts, em))
            if end_ts >= latest_ts:
                latest_ts = end_ts
                latest_email = em
            if end_ts > discovered_emails.get(em, 0):
                discovered_emails[em] = end_ts

            if known_cli_ids:
                for raw_u in set(CLI_UUID_STR_RE.findall(txt)):
                    cid = raw_u.lower()
                    if cid in known_cli_ids:
                        conv_spans.setdefault(cid, []).append((start_ts, end_ts, em))

    return {
        "conv_spans": conv_spans,
        "proc_spans": proc_spans,
        "emails": discovered_emails,
        "latest_email": latest_email,
        "latest_ts": latest_ts,
    }


def resolve_cli_event_account(
    conv_id: str,
    ev_ts: int,
    cli_auth: dict,
    fallback_email: str,
) -> tuple[str, bool]:
    """Return (resolved_email, is_exact_uuid_proof) for a `cli:` conversation event."""
    cid = conv_id.lower()
    cspans = cli_auth.get("conv_spans", {}).get(cid) or []
    if cspans:
        for s_ts, e_ts, em in reversed(cspans):
            if s_ts - 60 <= ev_ts <= e_ts + 300:
                return em, True
        return cspans[-1][2], True

    for s_ts, e_ts, em in reversed(cli_auth.get("proc_spans") or []):
        if s_ts - 15 <= ev_ts <= e_ts + 90:
            return em, False

    latest_em = cli_auth.get("latest_email") or ""
    latest_ts = int(cli_auth.get("latest_ts") or 0)
    if latest_em and latest_ts > 0 and abs(ev_ts - latest_ts) <= 6 * 3600:
        return latest_em, False

    return (fallback_email if fallback_email else UNASSIGNED_ACCOUNT), False


def sync_ledger(
    conv_dir: Path,
    cache_path: Path | None,
    ledger_path: Path | None,
    account_email: str | None = None,
    account_name: str = "",
    account_plan: str = "",
    account_tier: str = "",
    now_ts: int | None = None,
    extra_dirs: list[Path] | None = None,
    catalog_file: str | Path | None = None,
    relay_override: bool = False,
) -> dict:
    """Incrementally stamp newly observed (conv_key, gen_idx) events with the active account."""
    now = int(now_ts if now_ts is not None else datetime.now().timestamp())
    aliases = load_model_catalog(catalog_file)
    disk_cache = load_disk_cache(cache_path)
    cached_files: dict = disk_cache["files"]
    cache_dirty = False

    ledger = load_ledger(ledger_path)
    ledger_dirty = False

    active = "" if relay_override else (account_email or "").strip().lower()
    if active:
        accs = ledger["accounts"]
        prev = accs.get(active)
        if not isinstance(prev, dict):
            prev = {"email": active, "name": "", "alias": "", "plan": "", "tier": "", "first_seen": now, "last_seen": now}
            accs[active] = prev
            ledger_dirty = True
        if account_name and prev.get("name") != account_name:
            prev["name"] = account_name
            ledger_dirty = True
        if account_plan and prev.get("plan") != account_plan:
            prev["plan"] = account_plan
            ledger_dirty = True
        if account_tier and prev.get("tier") != account_tier:
            prev["tier"] = account_tier
            ledger_dirty = True
        if now - int(prev.get("last_seen") or 0) >= 30:
            prev["last_seen"] = now
            ledger_dirty = True

    first_init = int(ledger.get("initialized_at") or 0) == 0
    if first_init:
        ledger["initialized_at"] = now
        ledger_dirty = True

    db_sources = collect_db_sources(conv_dir, extra_dirs)
    known_cli_ids = {p.stem.lower() for _, tag, p in db_sources if tag == "cli"}
    cli_auth = scan_cli_auth_logs(extra_dirs, known_cli_ids) if (known_cli_ids and not relay_override) else {}
    for cli_em, cli_seen in (cli_auth.get("emails") or {}).items():
        accs = ledger["accounts"]
        prev_c = accs.get(cli_em)
        if not isinstance(prev_c, dict):
            accs[cli_em] = {"email": cli_em, "name": "", "alias": "", "plan": "", "tier": "", "first_seen": cli_seen, "last_seen": cli_seen}
            ledger_dirty = True
        elif cli_seen > int(prev_c.get("last_seen") or 0):
            prev_c["last_seen"] = cli_seen
            ledger_dirty = True

    live_cache_keys = {ck for ck, _, _ in db_sources}
    live_conv_keys = {(p.stem if tag == "app" else f"{tag}:{p.stem}") for _, tag, p in db_sources}

    for stale in [k for k in cached_files if k not in live_cache_keys]:
        del cached_files[stale]
        cache_dirty = True

    ev_map: dict = ledger["events"]
    for stale_k in [k for k in ev_map if k.rsplit(":", 1)[0] not in live_conv_keys]:
        del ev_map[stale_k]
        ledger_dirty = True

    for cache_key, tag, db_path in db_sources:
        stamp = db_stamp(db_path)
        entry = cached_files.get(cache_key)
        if entry is None or entry.get("stamp") != stamp:
            try:
                parsed = parse_db_events(db_path, aliases=aliases)
            except (sqlite3.Error, OSError):
                continue
            entry = {"stamp": stamp, "source": tag, "title": parsed["title"], "events": parsed["events"]}
            cached_files[cache_key] = entry
            cache_dirty = True

        conv_key = db_path.stem if tag == "app" else f"{tag}:{db_path.stem}"
        ev_list = entry.get("events") or []
        live_gen_idxs = {int(ev[0]) for ev in ev_list}
        # Clean up transient step-fallback event keys once gen_metadata flushes the turn
        prefix = f"{conv_key}:"
        for k in [ek for ek in ev_map if ek.startswith(prefix)]:
            try:
                gidx = int(k.rsplit(":", 1)[1])
            except ValueError:
                continue
            if gidx >= STEP_FALLBACK_IDX_OFFSET and gidx not in live_gen_idxs:
                del ev_map[k]
                ledger_dirty = True

        for ev in ev_list:
            ekey = f"{conv_key}:{ev[0]}"
            if tag == "cli" and not relay_override and cli_auth:
                resolved_em, exact_proof = resolve_cli_event_account(db_path.stem, int(ev[1]), cli_auth, active)
                if ekey not in ev_map or (exact_proof and ev_map.get(ekey) != resolved_em):
                    ev_map[ekey] = resolved_em
                    ledger_dirty = True
                continue
            if ekey not in ev_map:
                # Attribute to active Google account when signed in (and Relay mode is OFF);
                # otherwise record under UNASSIGNED_ACCOUNT (Relay / API).
                ev_map[ekey] = active if active else UNASSIGNED_ACCOUNT
                ledger_dirty = True

    if cache_dirty:
        save_disk_cache(cache_path, disk_cache)
    if ledger_dirty:
        save_ledger(ledger_path, ledger)

    return summarize_ledger(ledger, active)


def claim_unassigned(ledger_path: Path | None, target_email: str) -> dict:
    """Assign all unassigned historical events in the ledger to target_email."""
    target = (target_email or "").strip().lower()
    ledger = load_ledger(ledger_path)
    claimed = 0
    if target:
        ev_map: dict = ledger["events"]
        for k, v in list(ev_map.items()):
            if not v or v == UNASSIGNED_ACCOUNT:
                ev_map[k] = target
                claimed += 1
        if target not in ledger["accounts"]:
            now = int(datetime.now().timestamp())
            ledger["accounts"][target] = {
                "email": target,
                "name": "",
                "plan": "",
                "tier": "",
                "first_seen": now,
                "last_seen": now,
            }
        if claimed > 0:
            save_ledger(ledger_path, ledger)
    out = summarize_ledger(ledger, target)
    out["claimed"] = claimed
    return out


def save_family_group(
    ledger_path: Path | None,
    group_id: str,
    group_name: str,
    members_csv: str,
    clear: bool = False,
) -> dict:
    """Create, update, or dissolve a Family Group of shared-pool Google accounts."""
    ledger = load_ledger(ledger_path)
    fg_map = ledger.setdefault("family_groups", {})
    gid = re.sub(r"[^a-z0-9_-]+", "", (group_id or "").strip().lower()) or "fg_default"
    if clear:
        fg_map.pop(gid, None)
        save_ledger(ledger_path, ledger)
        return summarize_ledger(ledger, "")

    members: list[str] = []
    for raw_m in (members_csv or "").split(","):
        em = raw_m.strip().lower()
        if em and em != UNASSIGNED_ACCOUNT and em not in members:
            members.append(em)

    if len(members) < 2:
        fg_map.pop(gid, None)
        save_ledger(ledger_path, ledger)
        return summarize_ledger(ledger, members[0] if members else "")

    # Remove these members from any other family group so groups stay disjoint
    for other_id, other_grp in list(fg_map.items()):
        if other_id == gid or not isinstance(other_grp, dict):
            continue
        rem = [m for m in (other_grp.get("members") or []) if str(m).strip().lower() not in members]
        if len(rem) < 2:
            del fg_map[other_id]
        else:
            other_grp["members"] = rem

    now = int(datetime.now().timestamp())
    accs = ledger.setdefault("accounts", {})
    for em in members:
        if not isinstance(accs.get(em), dict):
            accs[em] = {"email": em, "name": "", "alias": "", "plan": "", "tier": "", "first_seen": now, "last_seen": now}

    fg_map[gid] = {
        "id": gid,
        "name": (group_name or "").strip()[:40] or "家庭组",
        "members": members,
    }
    save_ledger(ledger_path, ledger)
    return summarize_ledger(ledger, members[0])


def summarize_ledger(ledger: dict, active_email: str = "") -> dict:
    ev_map = ledger.get("events") or {}
    counts: dict[str, int] = {}
    for acc in ev_map.values():
        k = acc or UNASSIGNED_ACCOUNT
        counts[k] = counts.get(k, 0) + 1

    active = (active_email or "").strip().lower()
    fg_raw = ledger.get("family_groups") or {}
    member_to_group: dict[str, str] = {}
    family_groups_list: list[dict] = []
    active_family_group = ""
    if isinstance(fg_raw, dict):
        for gid, grp in fg_raw.items():
            if not isinstance(grp, dict):
                continue
            members = [str(m).strip().lower() for m in (grp.get("members") or []) if str(m).strip()]
            if len(members) < 2:
                continue
            for m in members:
                member_to_group[m] = str(gid)
            is_act_grp = bool(active and active in members)
            if is_act_grp:
                active_family_group = str(gid)
            family_groups_list.append({
                "id": str(gid),
                "name": str(grp.get("name") or "家庭组"),
                "members": members,
                "calls": sum(counts.get(m, 0) for m in members),
                "is_active": is_act_grp,
            })
    family_groups_list.sort(key=lambda g: (0 if g["is_active"] else 1, -g["calls"], g["id"]))

    accs_raw = ledger.get("accounts") or {}
    all_emails = set(accs_raw.keys()) | {k for k in counts if k != UNASSIGNED_ACCOUNT} | set(member_to_group.keys())
    if active:
        all_emails.add(active)

    accounts_list: list[dict] = []
    for em in all_emails:
        meta = accs_raw.get(em) if isinstance(accs_raw.get(em), dict) else {}
        accounts_list.append({
            "email": em,
            "name": meta.get("name") or "",
            "alias": meta.get("alias") or "",
            "plan": display_plan_name(meta.get("plan"), meta.get("tier")),
            "tier": meta.get("tier") or "",
            "calls": counts.get(em, 0),
            "is_active": em == active,
            "family_group_id": member_to_group.get(em, ""),
            "last_seen": int(meta.get("last_seen") or 0),
            "has_snapshot": bool((ledger.get("snapshots") or {}).get(em)),
        })
    accounts_list.sort(key=lambda x: (0 if x["is_active"] else 1, -x["last_seen"], x["email"]))

    return {
        "initialized_at": int(ledger.get("initialized_at") or 0),
        "active_account": active,
        "active_family_group": active_family_group,
        "family_groups": family_groups_list,
        "accounts": accounts_list,
        "unassigned_calls": counts.get(UNASSIGNED_ACCOUNT, 0),
        "total_calls": len(ev_map),
    }


# --- pricing -----------------------------------------------------------------


def load_pricing(pricing_file: str | None) -> list[dict]:
    """Merge default pricing rules with optional user overrides."""
    rules = [dict(r, is_custom=False) for r in DEFAULT_PRICING]
    if not pricing_file:
        return rules
    path = Path(pricing_file)
    if not path.is_file():
        return rules
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return rules

    overrides = raw.get("rules") if isinstance(raw, dict) else raw
    if not isinstance(overrides, list):
        return rules

    by_prefix = {r["prefix"]: i for i, r in enumerate(rules)}
    extra: list[dict] = []
    for item in overrides:
        if not isinstance(item, dict):
            continue
        prefix = str(item.get("prefix") or "").strip().lower()
        if not prefix:
            continue
        cleaned = {
            "prefix": prefix,
            "label": str(item.get("label") or prefix),
            "input": max(0.0, float(item.get("input") or 0.0)),
            "cache_read": max(0.0, float(item.get("cache_read") or 0.0)),
            "cache_write": max(0.0, float(item.get("cache_write") or 0.0)),
            "output": max(0.0, float(item.get("output") or 0.0)),
            "is_custom": True,
        }
        if prefix in by_prefix:
            rules[by_prefix[prefix]] = cleaned
        else:
            extra.append(cleaned)
    # Put custom added rules before the generic fallbacks, sorted longest-prefix first.
    if extra:
        extra.sort(key=lambda r: len(r["prefix"]), reverse=True)
        rules = extra + rules
    return rules


def resolve_pricing(slug: str, rules: list[dict], aliases: dict[str, tuple[str, str]] | None = None) -> dict:
    s = normalize_model_slug(slug, aliases)
    fallback = None
    best = None
    for r in rules:
        p = r["prefix"]
        if p == "default":
            fallback = r
            continue
        if s.startswith(p):
            if best is None or len(p) > len(best["prefix"]):
                best = r
    return best or fallback or DEFAULT_PRICING[-1]


def compute_cost(
    input_tok: int,
    cache_read_tok: int,
    cache_write_tok: int,
    output_tok: int,
    pricing: dict,
) -> tuple[float, float]:
    """Return (cost_usd, cache_savings_usd)."""
    p_in = float(pricing["input"])
    p_cr = float(pricing["cache_read"])
    p_cw = float(pricing["cache_write"])
    p_out = float(pricing["output"])
    cost = (
        input_tok * p_in
        + cache_read_tok * p_cr
        + cache_write_tok * p_cw
        + output_tok * p_out
    ) / 1_000_000.0
    savings = max(0.0, cache_read_tok * (p_in - p_cr) / 1_000_000.0)
    return cost, savings


# --- protobuf & db extraction ------------------------------------------------


def unpack_varints(buf: bytes) -> list[int]:
    out: list[int] = []
    pos, n = 0, len(buf)
    while pos < n:
        try:
            v, pos = read_varint(buf, pos)
            out.append(v)
        except ValueError:
            break
    return out


EFFORT_PAREN_RE = re.compile(
    r"\s*\((?:low|medium|high|xhigh|max|minimal|standard|fast|thinking|orchestrator)\)\s*",
    re.I,
)


def slug_from_display(display_name: str) -> str:
    # Preserve planner qualifiers like "(Neon)" / "(Carbon)" / "(Argon)", strip only effort suffixes.
    base = EFFORT_PAREN_RE.sub(" ", display_name or "").strip().lower()
    base = re.sub(r"[^a-z0-9.]+", "-", base).strip("-")
    return base


def extract_conversation_title(conn: sqlite3.Connection) -> str:
    """Return a short snippet from the first USER_INPUT step."""
    row = conn.execute(
        "SELECT step_payload FROM steps WHERE step_type = 14 ORDER BY idx ASC LIMIT 1"
    ).fetchone()
    if not row or not row[0]:
        return ""
    step_pb = Msg(row[0])
    ui = step_pb.msg(STEP_USER_INPUT)
    if ui is None:
        return ""
    text = ui.str(2).strip()
    if not text:
        return ""
    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if len(first_line) > 64:
        first_line = first_line[:61].rstrip() + "..."
    return first_line


def _extract_step_completion_ts(md: Msg) -> int:
    """Return the latest valid timestamp on a step metadata message (preferring completion over creation)."""
    best = 0
    for fn in (7, 8, 32, 6, 1):
        ts_msg = md.msg(fn)
        if ts_msg is not None:
            sec = ts_msg.int(1)
            if 1_600_000_000 < sec < 4_100_000_000 and sec > best:
                best = sec
    return best


def parse_db_events(db_path: Path, aliases: dict[str, tuple[str, str]] | None = None) -> dict:
    """Parse all generation usage events from a single conversation .db file."""
    lookup = aliases if aliases is not None else BUILTIN_MODEL_ALIASES
    uri = "file:" + db_path.as_posix() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        step_ts: dict[int, int] = {}
        step_usage_rows: list[tuple[int, int, Msg]] = []
        for sidx, stype, sm, sp in conn.execute("SELECT idx, step_type, metadata, step_payload FROM steps ORDER BY idx ASC"):
            md = Msg(sm) if sm else (Msg(sp).msg(5) if sp else None)
            if md is None:
                continue
            sec = _extract_step_completion_ts(md)
            if sec > 0:
                step_ts[sidx] = sec
            if stype == 15 and md.has(9):
                u9 = md.msg(9)
                if u9 is not None:
                    step_usage_rows.append((int(sidx), sec, u9))

        title = extract_conversation_title(conn)
        fallback_ts = int(db_path.stat().st_mtime)
        events: list[list] = []
        max_covered_step = -1
        all_have_spans = True

        for gen_idx, data in conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx ASC"):
            if not data:
                continue
            m = Msg(data)
            chat = m.msg(1)
            if chat is None:
                continue
            usage = chat.msg(4)
            if usage is None:
                continue

            enum_id = usage.int(1)
            input_tok = usage.int(2)
            output_tok = usage.int(3)
            cache_write_tok = usage.int(4)
            cache_read_tok = usage.int(5)
            thinking_tok = usage.int(9)
            response_tok = usage.int(10)

            if input_tok == 0 and output_tok == 0 and cache_read_tok == 0 and cache_write_tok == 0:
                continue

            if response_tok == 0 and output_tok > 0:
                response_tok = max(0, output_tok - thinking_tok)

            planner = m.msg(3)
            planner_slug = planner.str(28) if planner is not None else ""
            resp_model = chat.str(19)
            raw_display = chat.str(21)
            raw_slug, display_name = resolve_model_identity(
                planner_slug, resp_model, raw_display, enum_id=enum_id, aliases=lookup
            )

            ts = 0
            if m.has(2):
                step_idxs: list[int] = []
                for raw in m.fields[2]:
                    if isinstance(raw, bytes):
                        step_idxs.extend(unpack_varints(raw))
                    elif isinstance(raw, int):
                        step_idxs.append(raw)
                if step_idxs:
                    max_s = max(step_idxs)
                    if max_s > max_covered_step:
                        max_covered_step = max_s
                else:
                    all_have_spans = False
                # Prefer the latest completion timestamp across all steps in the generation span.
                for si in step_idxs:
                    if si in step_ts and step_ts[si] > ts:
                        ts = step_ts[si]
            else:
                all_have_spans = False
            if ts == 0:
                ts = events[-1][1] if events else fallback_ts

            # Compact tuple: [gen_idx, ts, slug, display_name, in, cr, cw, out, think, resp]
            events.append([
                int(gen_idx),
                int(ts),
                raw_slug,
                display_name,
                int(input_tok),
                int(cache_read_tok),
                int(cache_write_tok),
                int(output_tok),
                int(thinking_tok),
                int(response_tok),
            ])

        # Fallback to steps.metadata.model_usage (field 9) when gen_metadata is empty
        # or has trailing completed turns not yet flushed to gen_metadata.
        if step_usage_rows and (not events or (all_have_spans and max_covered_step >= 0)):
            cutoff = -1 if not events else max_covered_step
            for sidx, s_ts, u9 in step_usage_rows:
                if sidx <= cutoff:
                    continue
                in_tok = u9.int(2)
                out_tok = u9.int(3)
                cw_tok = u9.int(4)
                cr_tok = u9.int(5)
                think_tok = u9.int(9)
                resp_tok = u9.int(10)
                if in_tok == 0 and out_tok == 0 and cr_tok == 0 and cw_tok == 0:
                    continue
                if resp_tok == 0 and out_tok > 0:
                    resp_tok = max(0, out_tok - think_tok)
                enum_id = u9.int(1)
                slug, disp = resolve_model_identity("", "", "", enum_id=enum_id, aliases=lookup)
                ev_ts = s_ts if s_ts > 0 else (events[-1][1] if events else fallback_ts)
                events.append([
                    STEP_FALLBACK_IDX_OFFSET + sidx,
                    int(ev_ts),
                    slug,
                    disp,
                    int(in_tok),
                    int(cr_tok),
                    int(cw_tok),
                    int(out_tok),
                    int(think_tok),
                    int(resp_tok),
                ])
    finally:
        conn.close()

    return {
        "title": title,
        "events": events,
    }


def db_stamp(db_path: Path) -> str:
    parts = []
    for p in (db_path, Path(str(db_path) + "-wal")):
        try:
            st = p.stat()
            parts.append(f"{int(st.st_mtime * 1000)}:{st.st_size}")
        except OSError:
            parts.append("-")
    return "|".join(parts)


# --- aggregation -------------------------------------------------------------


def empty_bucket() -> dict:
    return {
        "calls": 0,
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "response_tokens": 0,
        "cost_usd": 0.0,
        "cache_savings_usd": 0.0,
    }


def add_to_bucket(
    bucket: dict,
    in_tok: int,
    cr_tok: int,
    cw_tok: int,
    out_tok: int,
    think_tok: int,
    resp_tok: int,
    cost: float,
    savings: float,
) -> None:
    bucket["calls"] += 1
    bucket["input_tokens"] += in_tok
    bucket["cache_read_tokens"] += cr_tok
    bucket["cache_write_tokens"] += cw_tok
    bucket["output_tokens"] += out_tok
    bucket["thinking_tokens"] += think_tok
    bucket["response_tokens"] += resp_tok
    bucket["cost_usd"] += cost
    bucket["cache_savings_usd"] += savings


def finalize_bucket(b: dict) -> dict:
    total_in = b["input_tokens"] + b["cache_read_tokens"] + b["cache_write_tokens"]
    total_tok = total_in + b["output_tokens"]
    hit_rate = (b["cache_read_tokens"] / total_in * 100.0) if total_in > 0 else 0.0
    uncached_equiv = b["cost_usd"] + b["cache_savings_usd"]
    savings_pct = (b["cache_savings_usd"] / uncached_equiv * 100.0) if uncached_equiv > 0 else 0.0
    out = dict(b)
    out["total_input_tokens"] = total_in
    out["total_tokens"] = total_tok
    out["cache_hit_rate"] = round(hit_rate, 2)
    out["cache_savings_pct"] = round(savings_pct, 1)
    out["cost_usd"] = round(b["cost_usd"], 6)
    out["cache_savings_usd"] = round(b["cache_savings_usd"], 6)
    return out


UUID_RE_B = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def scan_db_agent_links(db_path: Path) -> tuple[set[str], set[str], dict[str, str]]:
    """Return (linked_ids, spawned_ids, id_to_name) for swarm/subagent links in a single DB."""
    self_id = db_path.stem.lower()
    conv_dir = db_path.parent
    linked: set[str] = set()
    spawned: set[str] = set()
    names: dict[str, str] = {}
    uri = "file:" + db_path.as_posix() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return linked, spawned, names
    try:
        for stype, blob in conn.execute(
            "SELECT step_type, step_payload FROM steps WHERE step_type IN (101, 132)"
        ):
            if not blob:
                continue
            is_spawn_call = False
            label = ""
            if stype == 132:
                # Extract exact tool_name from step_payload protobuf (field 5 -> field 4 -> field 2)
                tool_name = ""
                args_json = ""
                try:
                    m = Msg(blob)
                    f5 = m.msg(5)
                    f4 = f5.msg(4) if f5 is not None else None
                    if f4 is not None:
                        tool_name = f4.str(2).strip()
                        args_json = f4.str(3).strip()
                except Exception:
                    tool_name = ""
                if tool_name not in ("swarm", "invoke_subagent", "send_message"):
                    continue
                is_spawn_call = tool_name in ("swarm", "invoke_subagent")
                if is_spawn_call and args_json:
                    try:
                        parsed_args = json.loads(args_json)
                        if isinstance(parsed_args, dict):
                            label = str(parsed_args.get("name") or parsed_args.get("Role") or "").strip()
                    except json.JSONDecodeError:
                        pass

            found_in_step: list[str] = []
            for raw_u in UUID_RE_B.findall(blob):
                u = raw_u.decode("ascii").lower()
                if u == self_id:
                    continue
                if (conv_dir / f"{u}.db").is_file():
                    if u not in found_in_step:
                        found_in_step.append(u)
                    linked.add(u)

            if is_spawn_call and found_in_step:
                for u in found_in_step:
                    spawned.add(u)
                    if label and u not in names:
                        names[u] = label
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return linked, spawned, names


def discover_swarm_tree(db_path: Path, max_members: int = 40) -> tuple[list[str], str | None, dict[str, str]]:
    """Discover all swarm/subagent DBs connected to db_path via 2-hop agent-link BFS."""
    start_id = db_path.stem.lower()
    conv_dir = db_path.parent
    visited: set[str] = {start_id}
    frontier: set[str] = {start_id}
    spawn_counts: dict[str, int] = {}
    all_spawned: set[str] = set()
    names: dict[str, str] = {}

    for _hop in range(2):
        next_frontier: set[str] = set()
        for cid in list(frontier):
            p = conv_dir / f"{cid}.db"
            if not p.is_file():
                continue
            linked, spawned, step_names = scan_db_agent_links(p)
            if spawned:
                spawn_counts[cid] = spawn_counts.get(cid, 0) + len(spawned)
                all_spawned.update(spawned)
            for k, v in step_names.items():
                if k not in names:
                    names[k] = v
            for u in linked:
                if u not in visited and len(visited) < max_members:
                    visited.add(u)
                    next_frontier.add(u)
        frontier = next_frontier
        if not frontier:
            break

    if len(visited) <= 1:
        return [], None, {}

    candidates = sorted(
        visited,
        key=lambda u: (0 if u not in all_spawned else 1, -spawn_counts.get(u, 0), u),
    )
    root_id = candidates[0]
    return sorted(visited), root_id, names


def classify_model_tier(ident: str) -> tuple[str, str, int, bool]:
    """Return (family_id, family_label, tier, is_orchestrator) for a model slug or display name."""
    s = (ident or "").strip().lower()
    if not s:
        return ("unknown", "Unknown", 0, False)
    is_orch = "orchestrator" in s
    if is_orch:
        if "neon" in s:
            return ("neon", "Orchestrator (Neon)", 3, True)
        if "argon" in s:
            return ("argon", "Orchestrator (Argon)", 2, True)
        if "hydrogen" in s or "flash-worker" in s:
            return ("hydrogen", "Hydrogen (Worker)", 1, True)
        return ("carbon", "Orchestrator (Carbon)", 4, True)
    if "flash-worker" in s or "hydrogen" in s:
        return ("hydrogen", "Hydrogen", 1, False)
    if "carbon" in s:
        return ("carbon", "Carbon", 4, False)
    if "neon" in s:
        return ("neon", "Neon", 3, False)
    if "argon" in s:
        return ("argon", "Argon", 2, False)
    if "flash-lite" in s or "flash_lite" in s:
        return ("flash", "Flash Lite", 1, False)
    if "flash" in s:
        return ("flash", "Flash", 1, False)
    if "opus" in s:
        return ("claude-opus", "Claude Opus", 4, False)
    if "sonnet" in s:
        return ("claude-sonnet", "Claude Sonnet", 3, False)
    if "haiku" in s:
        return ("claude-haiku", "Claude Haiku", 1, False)
    if "gpt-oss" in s:
        return ("gpt-oss", "GPT-OSS", 2, False)
    if "gpt-" in s:
        return ("gpt", "GPT", 3, False)
    if re.search(r"gemini-[23](?:\.\d+)?-pro", s):
        return ("gemini-pro", "Gemini Pro", 3, False)
    return ("unknown", "Unknown", 0, False)


def _msg_duration_sec(m: Msg | None) -> float:
    if m is None:
        return 0.0
    sec = m.int(1)
    nanos = m.int(2)
    if sec < 0 or sec > 86_400:
        return 0.0
    return max(0.0, float(sec) + float(nanos) / 1_000_000_000.0)


def _resolve_enum_slug(enum_or_ph: int | str, lookup: dict[str, tuple[str, str]]) -> str:
    if isinstance(enum_or_ph, int):
        if enum_or_ph <= 0:
            return ""
        key = str(enum_or_ph)
    else:
        key = (enum_or_ph or "").strip().lower()
    if not key:
        return ""
    if key in lookup:
        return lookup[key][0]
    m_ph = re.match(r"^model_placeholder_m(\d+)$", key)
    if m_ph:
        num_key = str(1000 + int(m_ph.group(1)))
        if num_key in lookup:
            return lookup[num_key][0]
    return ""


LMD_EXP_RE = re.compile(
    r"(\d{2,3})\s*(?:个\s*1\s*(?:到|至|~|-|–)\s*355|integers\s+from\s+1\s+to\s+355)",
    re.I,
)


def parse_lmd_numbers(text: str) -> list[int]:
    """Port of Ikaleio/lm-detector `parseNumbers`: longest 1..355 integer run not broken by letters."""
    if not text:
        return []
    runs: list[list[int]] = []
    current: list[int] = []
    prev_end = 0
    for m in re.finditer(r"\d+", text):
        sep = text[prev_end : m.start()]
        val = int(m.group(0))
        if current and any(ch.isalpha() for ch in sep):
            runs.append(current)
            current = []
        if 1 <= val <= 355:
            current.append(val)
        prev_end = m.end()
    if current:
        runs.append(current)
    best: list[int] = []
    for r in runs:
        if len(r) > len(best):
            best = r
    return best


def extract_lmd_samples(
    db_path: Path,
    aliases: dict[str, tuple[str, str]] | None = None,
    ledger: dict | None = None,
    account_mode: str = "combined",
    account_filter: str | None = None,
    allowed_set: set[str] | None = None,
    conv_key: str | None = None,
) -> list[dict]:
    """Auto-extract `lm-detector` 1..355 integer challenge replies from a conversation DB's `steps` table."""
    lookup = aliases if aliases is not None else BUILTIN_MODEL_ALIASES
    c_key = conv_key or db_path.stem
    uri = "file:" + db_path.as_posix() + "?mode=ro"
    samples: list[dict] = []
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return samples
    try:
        pending_expected = 300
        for sidx, stype, sm, sp in conn.execute("SELECT idx, step_type, metadata, step_payload FROM steps WHERE step_type IN (14, 15) ORDER BY idx ASC"):
            if not sp:
                continue
            pb = Msg(sp)
            if stype == 14:
                ui = pb.msg(STEP_USER_INPUT)
                if ui is not None:
                    utxt = ui.str(2)
                    em = LMD_EXP_RE.search(utxt)
                    if em:
                        n_req = int(em.group(1))
                        if 80 <= n_req <= 500:
                            pending_expected = n_req
            elif stype == 15:
                pr = pb.msg(20)
                if pr is None or pr.has(7):
                    continue
                rtxt = pr.str(1) or pr.str(8)
                if not rtxt or len(rtxt) < 160:
                    continue
                nums = parse_lmd_numbers(rtxt)
                min_req = max(80, int((pending_expected * 55 + 99) // 100))
                if len(nums) >= min_req:
                    md = Msg(sm) if sm else pb.msg(5)
                    ts = _extract_step_completion_ts(md) if md is not None else 0
                    u9 = md.msg(9) if md is not None and md.has(9) else None
                    enum_id = u9.int(1) if u9 is not None else 0
                    slug, disp = resolve_model_identity("", "", "", enum_id=enum_id, aliases=lookup) if enum_id else ("", "")
                    fam, lbl, _, _ = classify_model_tier(slug) if slug else ("unknown", disp or "", 0, False)
                    samples.append({
                        "step_idx": int(sidx),
                        "timestamp": int(ts),
                        "expected_count": int(pending_expected),
                        "parsed_count": len(nums),
                        "claimed_family": fam,
                        "claimed_label": lbl or disp,
                        "text": " ".join(str(v) for v in nums[:500]),
                    })

        if samples:
            # Refine claimed_family/claimed_label and per-turn account attribution via gen_metadata spans
            span_map: dict[int, tuple[str, str]] = {}
            step_gen_map: dict[int, int] = {}
            last_gm_idx: int | None = None
            for gm_idx, data in conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx ASC"):
                if not data:
                    continue
                last_gm_idx = int(gm_idx)
                gm = Msg(data)
                chat = gm.msg(1)
                if chat is None:
                    continue
                usage = chat.msg(4)
                enum_id = usage.int(1) if usage is not None else 0
                planner = gm.msg(3)
                p28 = planner.str(28) if planner is not None else ""
                c19 = chat.str(19)
                c21 = chat.str(21)
                slug, disp = resolve_model_identity(p28, c19, c21, enum_id=enum_id, aliases=lookup)
                fam, lbl, _, _ = classify_model_tier(slug)
                for raw in gm.fields.get(2, []):
                    s_list = unpack_varints(raw) if isinstance(raw, bytes) else ([raw] if isinstance(raw, int) else [])
                    for si in s_list:
                        step_gen_map[int(si)] = int(gm_idx)
                        if fam != "unknown" or lbl:
                            span_map[int(si)] = (fam, lbl or disp)

            fallback_acc = UNASSIGNED_ACCOUNT
            if ledger is not None:
                if last_gm_idx is not None:
                    fallback_acc = event_account(ledger, c_key, last_gm_idx)
                if fallback_acc == UNASSIGNED_ACCOUNT and isinstance(ledger.get("events"), dict):
                    prefix = f"{c_key}:"
                    for ek, ev in ledger["events"].items():
                        if ek.startswith(prefix) and ev:
                            fallback_acc = ev
                            break

            filtered_samples: list[dict] = []
            for s in samples:
                hit = span_map.get(s["step_idx"])
                if hit:
                    s["claimed_family"], s["claimed_label"] = hit
                mapped_gen = step_gen_map.get(s["step_idx"])
                ev_acc = event_account(ledger, c_key, mapped_gen) if (ledger is not None and mapped_gen is not None) else fallback_acc
                if ev_acc == UNASSIGNED_ACCOUNT and fallback_acc != UNASSIGNED_ACCOUNT:
                    ev_acc = fallback_acc
                s["account"] = ev_acc
                if matches_account_filter(ev_acc, account_mode, account_filter, allowed_set):
                    filtered_samples.append(s)
            samples = filtered_samples
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return samples[-6:]


def _detect_step_sig_kind(pb_bytes: bytes | None) -> str:
    """Inspect STEP_PLANNER_RESPONSE (field 20) for Google Tink or Anthropic cryptographic thought_signature."""
    if not pb_bytes:
        return ""
    pr = Msg(pb_bytes).msg(20)
    if pr is None:
        return ""
    blobs: list[bytes] = []
    if pr.has(14):
        blobs.append(pr.bytes(14))
    for tc in pr.msgs(7):
        if tc.has(7):
            blobs.append(tc.bytes(7))
    for raw_b in blobs:
        if len(raw_b) < 48:
            continue
        if raw_b.startswith(b"Et8C") or (
            len(raw_b) >= 100
            and all(43 <= b <= 122 for b in raw_b[:64])
        ):
            return "anthropic"
        inner = raw_b
        m1 = Msg(raw_b)
        if m1.has(2):
            m2 = m1.msg(2)
            if m2 is not None and m2.has(1):
                inner = m2.bytes(1)
            else:
                inner = m1.bytes(2)
        if len(inner) >= 60 and inner[0] == 1:
            return "tink"
    return ""


def _is_thinking_expected(req_slug: str, raw_disp: str, fam: str) -> bool:
    """Return True if the model variant is expected to use chain-of-thought thinking tokens."""
    s = f"{req_slug} {raw_disp}".strip().lower()
    if "thinking" in s:
        return True
    if re.search(r"\b(?:low|minimal)\b|-low\b", s):
        return False
    if fam in ("carbon", "neon"):
        return True
    if fam in ("claude-opus", "claude-sonnet") and re.search(r"\b(?:high|xhigh|max|medium)\b|-(?:high|xhigh|medium)\b", s):
        return True
    return False


def _recompute_fp_verdict(fp: dict) -> None:
    reasons: list[str] = fp.get("reasons") or []
    if fp.get("is_orch_worker"):
        status = "orch_worker"
    elif any(r in ("hydrogen_sub", "tier_drop") for r in reasons):
        status = "downgraded"
    elif reasons:
        status = "suspect"
    elif fp.get("is_trial"):
        status = "trial"
    elif fp.get("resp_verified"):
        status = "verified"
    else:
        status = "unverified"
    fp["status"] = status
    fp["is_diluted"] = status in ("downgraded", "suspect")
    fp["is_nerfed"] = any(r in ("zero_think", "think_throttled", "hydrogen_speed", "sig_mismatch") for r in reasons)
    fp["is_hydrogen_sub"] = (
        status == "downgraded"
        and ("hydrogen_sub" in reasons or fp.get("executed_family") in ("hydrogen", "flash"))
    )


def _build_call_fingerprint(
    req_ident: str,
    resp_model: str,
    exec_enum: int,
    m20_enum: str,
    route_channel: str,
    dur_s: float,
    ttft_s: float,
    out_tok: int,
    think_tok: int,
    lookup: dict[str, tuple[str, str]],
    is_worker_route: bool = False,
    raw_display: str = "",
    sig_kind: str = "",
    stream_s: float = 0.0,
    resp_tok: int = 0,
) -> dict:
    req_slug = normalize_model_slug(req_ident, lookup) or req_ident
    req_fam, req_lbl, req_tier, req_is_orch = classify_model_tier(req_slug or req_ident)

    resp_clean = (resp_model or "").strip()
    is_trial = "-trial" in resp_clean.lower()
    resp_verified = bool(resp_clean)

    enum_slug = _resolve_enum_slug(exec_enum, lookup)
    if resp_clean:
        exec_slug = normalize_model_slug(resp_clean, lookup) or resp_clean.lower()
    else:
        exec_slug = enum_slug

    exec_fam, exec_lbl, exec_tier, _ = classify_model_tier(exec_slug or resp_clean)
    if exec_fam == "unknown" and enum_slug:
        exec_fam, exec_lbl, exec_tier, _ = classify_model_tier(enum_slug)

    # Internal Orchestrator Hydrogen worker (`gemini-flash-worker-agy` / #1669)
    if exec_enum == 1669 or "flash-worker" in exec_slug:
        is_worker_route = True
        if req_tier < 2:
            req_fam, req_lbl, req_tier, req_is_orch = ("orchestrator", "Orchestrator", 3, True)

    if req_fam == "unknown" and exec_fam != "unknown":
        req_fam, req_lbl, req_tier = exec_fam, exec_lbl, exec_tier

    eff_resp_tok = resp_tok if resp_tok > 0 else max(0, out_tok - think_tok)
    tok_s = round(out_tok / dur_s, 1) if dur_s >= 0.1 and out_tok > 0 else 0.0
    # Pure visible streaming decode speed (`lm-detector` throughput.ts: reasoning stays inside TTFT; ignore <350ms buffered bursts)
    raw_dec_tps = (eff_resp_tok / stream_s) if (stream_s >= 0.35 and eff_resp_tok >= 32) else 0.0
    decode_tok_s = round(raw_dec_tps, 1) if 0.0 < raw_dec_tps <= 650.0 else 0.0
    think_pct = round(think_tok / out_tok * 100.0, 1) if out_tok > 0 else 0.0
    think_expected = _is_thinking_expected(req_slug, raw_display, req_fam)

    sig_verified = bool(
        (sig_kind == "tink" and not exec_fam.startswith("claude"))
        or (sig_kind == "anthropic" and exec_fam.startswith("claude"))
    )
    sig_mismatch = bool(
        (sig_kind == "tink" and exec_fam.startswith("claude"))
        or (sig_kind == "anthropic" and exec_fam in ("carbon", "neon", "argon", "hydrogen", "flash"))
    )

    is_orch_worker = bool(
        (is_worker_route or req_is_orch)
        and exec_fam in ("hydrogen", "flash")
        and (exec_enum == 1669 or "flash-worker" in exec_slug or route_channel == "bot" or req_is_orch)
    )

    reasons: list[str] = []
    if is_orch_worker:
        # Expected Orchestrator Planner->Hydrogen Worker delegation: NOT counted as dilution/nerf
        pass
    elif req_tier > 0 and exec_tier > 0 and exec_tier < req_tier:
        reasons.append("hydrogen_sub" if exec_fam in ("hydrogen", "flash") else "tier_drop")
    else:
        if sig_mismatch:
            reasons.append("sig_mismatch")

        # Same-ID physical speed anomaly (Hydrogen/Flash bandwidth under a Tier 3/4 label)
        if req_tier >= 3:
            if not resp_verified and out_tok >= 180 and think_tok == 0 and tok_s >= 105.0:
                reasons.append("hydrogen_speed")
            elif resp_verified and dur_s >= 1.5:
                if req_tier >= 4 and (
                    (out_tok >= 250 and tok_s >= 155.0)
                    or (250 <= out_tok <= 2500 and tok_s >= 120.0 and think_pct < 8.0)
                    or (stream_s >= 1.2 and eff_resp_tok >= 250 and decode_tok_s >= 220.0 and think_pct < 12.0)
                ):
                    reasons.append("hydrogen_speed")
                elif req_tier == 3 and (
                    (out_tok >= 250 and tok_s >= 165.0)
                    or (250 <= out_tok <= 2500 and tok_s >= 135.0 and think_pct < 5.0)
                    or (stream_s >= 1.2 and eff_resp_tok >= 250 and decode_tok_s >= 240.0 and think_pct < 8.0)
                ):
                    reasons.append("hydrogen_speed")

        # Same-ID thinking bypass / throttling on thinking-enabled Pro/Opus/Neon/Carbon models
        if req_tier >= 3 and think_expected and resp_verified:
            if out_tok >= 220 and think_tok == 0:
                reasons.append("zero_think")
            elif out_tok >= 500 and 0 < think_tok <= 10 and think_pct < 1.0 and tok_s >= 95.0:
                reasons.append("think_throttled")

    fp = {
        "status": "unverified",
        "reasons": reasons,
        "is_diluted": False,
        "is_nerfed": False,
        "is_hydrogen": exec_fam == "hydrogen",
        "is_hydrogen_sub": False,
        "is_orch_worker": is_orch_worker,
        "is_worker_route": bool(is_worker_route or req_is_orch),
        "is_trial": is_trial,
        "resp_verified": resp_verified,
        "sig_kind": sig_kind,
        "sig_verified": sig_verified,
        "think_expected": think_expected,
        "think_pct": think_pct,
        "out_tokens": int(out_tok),
        "think_tokens": int(think_tok),
        "requested_slug": req_slug,
        "requested_family": req_fam,
        "requested_label": req_lbl,
        "requested_tier": req_tier,
        "response_model": resp_clean,
        "executed_slug": exec_slug,
        "executed_family": exec_fam,
        "executed_label": exec_lbl,
        "executed_tier": exec_tier,
        "enum_id": int(exec_enum),
        "m20_enum": m20_enum,
        "route_channel": route_channel,
        "duration_s": round(dur_s, 2),
        "ttft_s": round(ttft_s, 2),
        "stream_s": round(stream_s, 2),
        "tok_per_sec": tok_s,
        "decode_tok_per_sec": decode_tok_s,
    }
    _recompute_fp_verdict(fp)
    return fp


def _apply_session_degradation_context(ordered_fps: list[dict]) -> None:
    """Detect session-relative thinking collapse and unverified gateway zero-thinking drops."""
    if not ordered_fps:
        return

    # 1. Track which enum IDs in this DB are proven to report `thinking_tokens > 0`.
    enums_with_thinking: set[int] = {
        int(fp["enum_id"])
        for fp in ordered_fps
        if int(fp.get("think_tokens") or 0) > 0 and int(fp.get("enum_id") or 0) > 0
    }

    # If a gateway enum in this session normally reports thinking_tokens > 0,
    # a substantial turn (`out_tokens >= 220`) dropping to `0` thinking is a true zero-think bypass.
    for fp in ordered_fps:
        if (
            fp.get("status") not in ("downgraded", "orch_worker")
            and not fp.get("resp_verified")
            and fp.get("requested_tier", 0) >= 3
            and fp.get("think_expected")
            and int(fp.get("enum_id") or 0) in enums_with_thinking
            and int(fp.get("out_tokens") or 0) >= 220
            and int(fp.get("think_tokens") or 0) == 0
            and "zero_think" not in fp["reasons"]
        ):
            fp["reasons"].append("zero_think")
            _recompute_fp_verdict(fp)

    # 2. Compute healthy baseline median thinking % across substantial Tier >= 3 turns.
    healthy_pcts = sorted(
        float(fp.get("think_pct") or 0.0)
        for fp in ordered_fps
        if fp.get("requested_tier", 0) >= 3
        and fp.get("think_expected")
        and int(fp.get("out_tokens") or 0) >= 300
        and float(fp.get("think_pct") or 0.0) >= 5.0
    )
    baseline_med = healthy_pcts[len(healthy_pcts) // 2] if len(healthy_pcts) >= 3 else 0.0

    # 3. Detect >= 3 consecutive substantial turns with severely throttled thinking.
    streak: list[dict] = []
    for fp in ordered_fps:
        if fp.get("status") in ("downgraded", "orch_worker"):
            continue
        out_t = int(fp.get("out_tokens") or 0)
        if fp.get("requested_tier", 0) < 3 or not fp.get("think_expected") or out_t < 300:
            continue
        can_measure_think = bool(fp.get("resp_verified") or int(fp.get("enum_id") or 0) in enums_with_thinking)
        if not can_measure_think:
            continue
        th_t = int(fp.get("think_tokens") or 0)
        th_pct = float(fp.get("think_pct") or 0.0)
        is_shallow = (th_pct < 3.0 and th_t < 25) or (
            baseline_med >= 24.0 and th_pct < (baseline_med / 7.0) and th_t < 30
        )
        if is_shallow:
            streak.append(fp)
            if len(streak) >= 3:
                for s_fp in streak:
                    if "zero_think" not in s_fp["reasons"] and "think_throttled" not in s_fp["reasons"]:
                        s_fp["reasons"].append("think_throttled")
                        _recompute_fp_verdict(s_fp)
        else:
            streak = []


def extract_db_fingerprints(
    db_path: Path,
    aliases: dict[str, tuple[str, str]] | None = None,
) -> dict[int, dict]:
    """Extract per-turn backend model fingerprints keyed by event `idx` for a conversation DB."""
    lookup = aliases if aliases is not None else BUILTIN_MODEL_ALIASES
    out: dict[int, dict] = {}
    uri = "file:" + db_path.as_posix() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return out

    try:
        step_timing: dict[int, tuple[float, int, str]] = {}
        step_fallback: list[tuple[int, int, float, str, Msg]] = []
        for sidx, stype, sm, sp in conn.execute("SELECT idx, step_type, metadata, step_payload FROM steps ORDER BY idx ASC"):
            md = Msg(sm) if sm else (Msg(sp).msg(5) if sp else None)
            sig_kind = _detect_step_sig_kind(sp) if stype == 15 and sp else ""
            if md is None:
                if sig_kind:
                    step_timing[int(sidx)] = (0.0, 0, sig_kind)
                continue
            s_enum = md.int(11)
            dur = 0.0
            if stype == 15:
                t1_m, t6_m, t7_m = md.msg(1), md.msg(6), md.msg(7) or md.msg(8)
                t_start_m = t6_m if (t6_m and t6_m.int(1) > 1_600_000_000) else t1_m
                if t_start_m and t7_m and t7_m.int(1) > 1_600_000_000 and t_start_m.int(1) > 1_600_000_000:
                    d = (t7_m.int(1) + t7_m.int(2) / 1e9) - (t_start_m.int(1) + t_start_m.int(2) / 1e9)
                    if 0.0 < d < 3600.0:
                        dur = d
                if md.has(9):
                    u9 = md.msg(9)
                    if u9 is not None:
                        step_fallback.append((int(sidx), int(s_enum), dur, sig_kind, u9))
            step_timing[int(sidx)] = (dur, int(s_enum), sig_kind)

        gm_rows = conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx ASC").fetchall()

        # Check if the latest planner config on this DB is an Orchestrator wrapper
        # (Desktop strips `gm.msg(3)` on older turns and keeps it on the latest row).
        latest_planner_slug = ""
        for _gidx, raw_data in reversed(gm_rows):
            if not raw_data:
                continue
            pl = Msg(raw_data).msg(3)
            if pl is not None:
                p28 = pl.str(28)
                p1 = pl.int(1)
                cand = p28 or _resolve_enum_slug(p1, lookup)
                if cand:
                    latest_planner_slug = cand
                    break

        sticky_orch_slug = ""
        sticky_req_slug = ""
        max_covered_step = -1
        all_have_spans = True
        ordered_keys: list[int] = []

        for gen_idx, data in gm_rows:
            if not data:
                continue
            m = Msg(data)
            chat = m.msg(1)
            if chat is None:
                continue
            usage = chat.msg(4)
            if usage is None:
                continue

            in_tok = usage.int(2)
            out_tok = usage.int(3)
            cw_tok = usage.int(4)
            cr_tok = usage.int(5)
            think_tok = usage.int(9)
            resp_tok = usage.int(10) or max(0, out_tok - think_tok)
            if in_tok == 0 and out_tok == 0 and cr_tok == 0 and cw_tok == 0:
                continue

            pl = m.msg(3)
            p28 = pl.str(28) if pl is not None else ""
            p1 = pl.int(1) if pl is not None else 0
            turn_planner = p28 or _resolve_enum_slug(p1, lookup)
            if turn_planner:
                sticky_req_slug = turn_planner
                if "orchestrator" in turn_planner.lower():
                    sticky_orch_slug = turn_planner
                elif "flash-worker" not in turn_planner.lower():
                    sticky_orch_slug = ""

            m20_map = {e.str(1): e.str(2) for e in chat.msgs(20)}
            m20_enum = m20_map.get("model_enum", "")
            m20_slug = _resolve_enum_slug(m20_enum, lookup)
            c19 = chat.str(19)
            c21 = chat.str(21)
            c17 = chat.msg(17)
            c17_u = c17.msg(2) if c17 is not None else None
            exec_enum = usage.int(1) or (c17_u.int(1) if c17_u is not None else 0) or chat.int(3)

            is_worker_turn = (
                exec_enum == 1669
                or "flash-worker" in (m20_slug or "").lower()
                or "hydrogen (orchestrator)" in (c21 or "").lower()
            )
            if not turn_planner and not is_worker_turn:
                if m20_slug and "orchestrator" in m20_slug.lower():
                    sticky_orch_slug = m20_slug
                elif m20_slug or c21:
                    sticky_orch_slug = ""

            if turn_planner and not is_worker_turn:
                req_ident = turn_planner
            elif sticky_orch_slug:
                req_ident = sticky_orch_slug
            elif m20_slug and not is_worker_turn:
                req_ident = m20_slug
            elif c21 and not is_worker_turn:
                req_ident = slug_from_display(c21) or c21
            else:
                req_ident = sticky_req_slug or latest_planner_slug or m20_slug or c21

            u6 = usage.int(6)
            u7 = usage.str(7)
            if u7.startswith("bot-"):
                route_channel = "bot"
            elif u6 in (24, 26):
                route_channel = "vertex"
            else:
                route_channel = "gateway"

            ttft_s = _msg_duration_sec(chat.msg(11))
            stream_s = _msg_duration_sec(chat.msg(12))
            dur_s = ttft_s + stream_s

            step_idxs: list[int] = []
            if m.has(2):
                for raw in m.fields[2]:
                    if isinstance(raw, bytes):
                        step_idxs.extend(unpack_varints(raw))
                    elif isinstance(raw, int):
                        step_idxs.append(raw)
                if step_idxs:
                    max_s = max(step_idxs)
                    if max_s > max_covered_step:
                        max_covered_step = max_s
                else:
                    all_have_spans = False
            else:
                all_have_spans = False

            sig_kind = ""
            for si in step_idxs:
                sk = step_timing.get(si, (0.0, 0, ""))[2]
                if sk:
                    sig_kind = sk
                    break

            if dur_s <= 0.0 and step_idxs:
                dur_s = sum(step_timing.get(si, (0.0, 0, ""))[0] for si in step_idxs)

            key_idx = int(gen_idx)
            out[key_idx] = _build_call_fingerprint(
                req_ident=req_ident,
                resp_model=c19,
                exec_enum=exec_enum,
                m20_enum=m20_enum,
                route_channel=route_channel,
                dur_s=dur_s,
                ttft_s=ttft_s,
                out_tok=out_tok,
                think_tok=think_tok,
                lookup=lookup,
                is_worker_route=bool(sticky_orch_slug or is_worker_turn),
                raw_display=c21,
                sig_kind=sig_kind,
                stream_s=stream_s,
                resp_tok=resp_tok,
            )
            ordered_keys.append(key_idx)

        if step_fallback and (not out or (all_have_spans and max_covered_step >= 0)):
            cutoff = -1 if not out else max_covered_step
            for sidx, s_enum, s_dur, s_sig, u9 in step_fallback:
                if sidx <= cutoff:
                    continue
                in_tok = u9.int(2)
                out_tok = u9.int(3)
                cw_tok = u9.int(4)
                cr_tok = u9.int(5)
                think_tok = u9.int(9)
                if in_tok == 0 and out_tok == 0 and cr_tok == 0 and cw_tok == 0:
                    continue
                u_enum = u9.int(1) or s_enum
                req_ident = sticky_orch_slug or latest_planner_slug or _resolve_enum_slug(s_enum, lookup) or _resolve_enum_slug(u_enum, lookup)
                u7 = u9.str(7)
                u6 = u9.int(6)
                route_channel = "bot" if u7.startswith("bot-") else ("vertex" if u6 in (24, 26) else "gateway")
                fb_idx = STEP_FALLBACK_IDX_OFFSET + sidx
                out[fb_idx] = _build_call_fingerprint(
                    req_ident=req_ident,
                    resp_model="",
                    exec_enum=u_enum,
                    m20_enum="",
                    route_channel=route_channel,
                    dur_s=s_dur,
                    ttft_s=0.0,
                    out_tok=out_tok,
                    think_tok=think_tok,
                    lookup=lookup,
                    is_worker_route=bool(sticky_orch_slug),
                    raw_display="",
                    sig_kind=s_sig,
                )
                ordered_keys.append(fb_idx)

        _apply_session_degradation_context([out[k] for k in ordered_keys])
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def summarize_fingerprints(fps: list[dict]) -> dict:
    """Aggregate per-call model fingerprints into session-level dilution & cognitive degradation metrics."""
    total = len(fps)
    verified_cnt = 0
    sig_verified_cnt = 0
    tink_sig_cnt = 0
    anthropic_sig_cnt = 0
    unverified_cnt = 0
    trial_cnt = 0
    orch_worker_cnt = 0
    downgraded_cnt = 0
    suspect_cnt = 0
    throttled_cnt = 0
    speed_anomaly_cnt = 0
    sig_mismatch_cnt = 0
    hydrogen_cnt = 0
    hydrogen_sub_cnt = 0
    total_out_tok = 0
    total_think_tok = 0
    tps_vals: list[float] = []
    dec_tps_vals: list[float] = []
    req_counts: dict[str, tuple[int, str, int]] = {}
    exec_groups: dict[str, dict] = {}
    route_items: list[dict] = []
    think_items: list[dict] = []
    speed_items: list[dict] = []
    sig_mismatch_items: list[dict] = []
    trial_items: list[dict] = []

    for pos, fp in enumerate(fps):
        st = fp.get("status") or "unverified"
        reasons = fp.get("reasons") or []
        c_idx = int(fp.get("idx") if fp.get("idx") is not None else pos)
        c_ts = int(fp.get("timestamp") or 0)
        if st == "verified":
            verified_cnt += 1
        elif st == "orch_worker":
            orch_worker_cnt += 1
            if fp.get("resp_verified"):
                verified_cnt += 1
        elif st == "trial":
            trial_cnt += 1
            t_item = {
                "idx": c_idx,
                "timestamp": c_ts,
                "requested_label": str(fp.get("requested_label") or ""),
                "response_model": str(fp.get("response_model") or fp.get("executed_label") or ""),
            }
            if fp.get("conv_title"):
                t_item["conv_title"] = str(fp["conv_title"])
            if fp.get("account"):
                t_item["account"] = str(fp["account"])
            trial_items.append(t_item)
        elif st == "downgraded":
            downgraded_cnt += 1
            r_item = {
                "idx": c_idx,
                "timestamp": c_ts,
                "requested_label": str(fp.get("requested_label") or ""),
                "executed_label": str(fp.get("executed_label") or ""),
                "response_model": str(fp.get("response_model") or ""),
                "enum_id": int(fp.get("enum_id") or 0),
                "is_hydrogen_sub": bool(fp.get("is_hydrogen_sub")),
            }
            if fp.get("conv_title"):
                r_item["conv_title"] = str(fp["conv_title"])
            if fp.get("account"):
                r_item["account"] = str(fp["account"])
            route_items.append(r_item)
        elif st == "suspect":
            suspect_cnt += 1
        else:
            unverified_cnt += 1

        if fp.get("sig_verified"):
            sig_verified_cnt += 1
            if fp.get("sig_kind") == "tink":
                tink_sig_cnt += 1
            elif fp.get("sig_kind") == "anthropic":
                anthropic_sig_cnt += 1
        if "zero_think" in reasons or "think_throttled" in reasons:
            throttled_cnt += 1
            th_item = {
                "idx": c_idx,
                "timestamp": c_ts,
                "requested_label": str(fp.get("requested_label") or ""),
                "response_model": str(fp.get("response_model") or fp.get("executed_label") or ""),
                "think_tokens": int(fp.get("think_tokens") or 0),
                "out_tokens": int(fp.get("out_tokens") or 0),
                "think_pct": float(fp.get("think_pct") or 0.0),
                "reason": "zero_think" if "zero_think" in reasons else "think_throttled",
            }
            if fp.get("conv_title"):
                th_item["conv_title"] = str(fp["conv_title"])
            if fp.get("account"):
                th_item["account"] = str(fp["account"])
            think_items.append(th_item)
        if "hydrogen_speed" in reasons:
            speed_anomaly_cnt += 1
            sp_item = {
                "idx": c_idx,
                "timestamp": c_ts,
                "requested_label": str(fp.get("requested_label") or ""),
                "response_model": str(fp.get("response_model") or fp.get("executed_label") or ""),
                "tok_per_sec": float(fp.get("tok_per_sec") or 0.0),
                "decode_tok_per_sec": float(fp.get("decode_tok_per_sec") or 0.0),
                "think_pct": float(fp.get("think_pct") or 0.0),
            }
            if fp.get("conv_title"):
                sp_item["conv_title"] = str(fp["conv_title"])
            if fp.get("account"):
                sp_item["account"] = str(fp["account"])
            speed_items.append(sp_item)
        if "sig_mismatch" in reasons:
            sig_mismatch_cnt += 1
            sm_item = {
                "idx": c_idx,
                "timestamp": c_ts,
                "requested_label": str(fp.get("requested_label") or ""),
                "response_model": str(fp.get("response_model") or ""),
                "sig_kind": str(fp.get("sig_kind") or ""),
            }
            if fp.get("conv_title"):
                sm_item["conv_title"] = str(fp["conv_title"])
            if fp.get("account"):
                sm_item["account"] = str(fp["account"])
            sig_mismatch_items.append(sm_item)

        if fp.get("is_hydrogen"):
            hydrogen_cnt += 1
        if fp.get("is_hydrogen_sub"):
            hydrogen_sub_cnt += 1

        total_out_tok += int(fp.get("out_tokens") or 0)
        total_think_tok += int(fp.get("think_tokens") or 0)

        tps = float(fp.get("tok_per_sec") or 0.0)
        if tps > 0:
            tps_vals.append(tps)
        dtps = float(fp.get("decode_tok_per_sec") or 0.0)
        if dtps > 0:
            dec_tps_vals.append(dtps)

        rfam = str(fp.get("requested_family") or "unknown")
        rlbl = str(fp.get("requested_label") or "Unknown")
        rtier = int(fp.get("requested_tier") or 0)
        prev_r = req_counts.get(rfam)
        req_counts[rfam] = ((prev_r[0] if prev_r else 0) + 1, rlbl, rtier)

        resp_m = str(fp.get("response_model") or "")
        enum_id = int(fp.get("enum_id") or 0)
        efam = str(fp.get("executed_family") or "unknown")
        elbl = str(fp.get("executed_label") or "Unknown")
        gkey = f"{resp_m or efam}#{enum_id}"
        grp = exec_groups.get(gkey)
        if grp is None:
            grp = {
                "key": gkey,
                "response_model": resp_m,
                "executed_slug": str(fp.get("executed_slug") or ""),
                "executed_family": efam,
                "executed_label": elbl,
                "enum_id": enum_id,
                "calls": 0,
                "diluted_calls": 0,
                "nerfed_calls": 0,
                "orch_worker_calls": 0,
                "is_trial": bool(fp.get("is_trial")),
                "resp_verified": bool(fp.get("resp_verified")),
                "_tps": [],
            }
            exec_groups[gkey] = grp
        grp["calls"] += 1
        if fp.get("is_orch_worker"):
            grp["orch_worker_calls"] += 1
        if fp.get("is_diluted"):
            grp["diluted_calls"] += 1
        if fp.get("is_nerfed"):
            grp["nerfed_calls"] += 1
        if tps > 0:
            grp["_tps"].append(tps)

    diluted_cnt = downgraded_cnt + suspect_cnt
    primary_fam, primary_lbl, primary_tier = "unknown", "Unknown", 0
    if req_counts:
        best_fam = max(req_counts.items(), key=lambda kv: (kv[1][0], kv[1][2]))
        primary_fam = best_fam[0]
        primary_lbl = best_fam[1][1]
        primary_tier = best_fam[1][2]

    by_executed: list[dict] = []
    for grp in exec_groups.values():
        gtps = grp.pop("_tps")
        grp["share_pct"] = round(grp["calls"] / total * 100.0, 1) if total > 0 else 0.0
        grp["avg_tok_per_sec"] = round(sum(gtps) / len(gtps), 1) if gtps else 0.0
        grp["is_diluted"] = grp["diluted_calls"] > 0
        by_executed.append(grp)
    by_executed.sort(key=lambda g: (-g["calls"], g["enum_id"]))

    avg_think_pct = round(total_think_tok / total_out_tok * 100.0, 1) if total_out_tok > 0 else 0.0

    return {
        "total_calls": total,
        "verified_calls": verified_cnt,
        "sig_verified_calls": sig_verified_cnt,
        "tink_sig_calls": tink_sig_cnt,
        "anthropic_sig_calls": anthropic_sig_cnt,
        "unverified_calls": unverified_cnt,
        "trial_calls": trial_cnt,
        "orch_worker_calls": orch_worker_cnt,
        "orch_mode_active": bool(orch_worker_cnt > 0 or any(fp.get("is_worker_route") for fp in fps)),
        "downgraded_calls": downgraded_cnt,
        "suspect_calls": suspect_cnt,
        "throttled_calls": throttled_cnt,
        "speed_anomaly_calls": speed_anomaly_cnt,
        "sig_mismatch_calls": sig_mismatch_cnt,
        "diluted_calls": diluted_cnt,
        "dilution_rate_pct": round(diluted_cnt / total * 100.0, 1) if total > 0 else 0.0,
        "nerf_rate_pct": round(suspect_cnt / total * 100.0, 1) if total > 0 else 0.0,
        "hydrogen_calls": hydrogen_cnt,
        "hydrogen_rate_pct": round(hydrogen_cnt / total * 100.0, 1) if total > 0 else 0.0,
        "hydrogen_sub_calls": hydrogen_sub_cnt,
        "avg_think_pct": avg_think_pct,
        "avg_tok_per_sec": round(sum(tps_vals) / len(tps_vals), 1) if tps_vals else 0.0,
        "avg_decode_tok_per_sec": round(sum(dec_tps_vals) / len(dec_tps_vals), 1) if dec_tps_vals else 0.0,
        "primary_requested_family": primary_fam,
        "primary_requested_label": primary_lbl,
        "primary_requested_tier": primary_tier,
        "by_executed": by_executed,
        "route_items": list(reversed(route_items[-15:])),
        "think_items": list(reversed(think_items[-15:])),
        "speed_items": list(reversed(speed_items[-15:])),
        "sig_mismatch_items": list(reversed(sig_mismatch_items[-15:])),
        "trial_items": list(reversed(trial_items[-15:])),
    }


def analyze_session_billing(
    ordered_calls: list[dict],
    rules: list[dict],
    aliases: dict[str, tuple[str, str]] | None = None,
) -> dict:
    """Detect local billing anomalies (cache-busting spikes, 0-output billed calls, rapid retry loops) with 0 token cost."""
    cache_bust_cnt = 0
    cache_bust_extra = 0.0
    empty_cnt = 0
    empty_usd = 0.0
    retry_cnt = 0
    flagged_cnt = 0
    cache_bust_items: list[dict] = []
    empty_retry_items: list[dict] = []

    total_actual_usd = 0.0
    total_ideal_usd = 0.0
    total_in_all = 0

    prev_total_in = 0
    prev_ts = 0
    prev_out = 999
    prev_model = ""

    for idx_pos, c in enumerate(ordered_calls):
        in_t = int(c.get("input_tokens") or 0)
        cr_t = int(c.get("cache_read_tokens") or 0)
        cw_t = int(c.get("cache_write_tokens") or 0)
        out_t = int(c.get("output_tokens") or 0)
        ts = int(c.get("timestamp") or 0)
        cur_model = str(c.get("display_name") or c.get("model_id") or "")
        cost = float(c.get("cost_usd") or 0.0)
        hit = float(c.get("cache_hit_rate") or 0.0)
        tot_in = in_t + cr_t + cw_t
        total_in_all += tot_in
        total_actual_usd += cost

        pricing = resolve_pricing(str(c.get("model_id") or ""), rules, aliases)
        p_in = float(pricing["input"])
        p_cr = float(pricing["cache_read"])

        if idx_pos == 0 or tot_in < 10_000:
            total_ideal_usd += cost
        else:
            ideal_cr = int(tot_in * 0.85)
            ideal_in = max(0, tot_in - ideal_cr - cw_t)
            ideal_cost, _ = compute_cost(ideal_in, ideal_cr, cw_t, out_t, pricing)
            total_ideal_usd += min(cost, ideal_cost)

        flags: list[str] = []
        # 1. Warm cache-busting bug: same model, active <=4.5min window (not idle TTL expiry), context didn't compact, yet hit <25%
        if (
            idx_pos >= 1
            and prev_model == cur_model
            and prev_ts > 0
            and 0 <= (ts - prev_ts) <= 270
            and prev_total_in >= 20_000
            and tot_in >= max(25_000, int(prev_total_in * 0.7))
            and in_t >= 20_000
            and hit < 25.0
        ):
            expected_cached_tok = max(0, int(min(prev_total_in, tot_in) * 0.85) - cr_t)
            extra = max(0.0, expected_cached_tok * max(0.0, p_in - p_cr) / 1_000_000.0)
            if extra > 0.005:
                flags.append("cache_bust")
                cache_bust_cnt += 1
                cache_bust_extra += extra
                cb_item = {
                    "idx": int(c.get("idx") if c.get("idx") is not None else idx_pos),
                    "timestamp": ts,
                    "model": cur_model,
                    "gap_sec": max(0, ts - prev_ts),
                    "prev_in_tokens": prev_total_in,
                    "total_in_tokens": tot_in,
                    "uncached_in_tokens": in_t,
                    "cache_read_tokens": cr_t,
                    "hit_rate": round(hit, 1),
                    "actual_cost_usd": round(cost, 4),
                    "ideal_cost_usd": round(max(0.0, cost - extra), 4),
                    "extra_usd": round(extra, 4),
                    "input_rate": p_in,
                    "cache_rate": p_cr,
                }
                if c.get("conv_title"):
                    cb_item["conv_title"] = str(c["conv_title"])
                if c.get("account"):
                    cb_item["account"] = str(c["account"])
                cache_bust_items.append(cb_item)

        # 2. Empty / timed-out response that still billed significant input tokens
        if out_t == 0 and tot_in >= 4_000 and cost > 0:
            flags.append("empty_billed")
            empty_cnt += 1
            empty_usd += cost

        # 3. Rapid retry loop within <= 4s after an aborted / tiny-output turn
        if (
            idx_pos >= 1
            and prev_ts > 0
            and 0 <= (ts - prev_ts) <= 4
            and prev_out < 30
            and tot_in >= 15_000
        ):
            flags.append("rapid_retry")
            retry_cnt += 1

        if "empty_billed" in flags or "rapid_retry" in flags:
            er_item = {
                "idx": int(c.get("idx") if c.get("idx") is not None else idx_pos),
                "timestamp": ts,
                "model": cur_model,
                "flags": [fl for fl in flags if fl in ("empty_billed", "rapid_retry")],
                "gap_sec": max(0, ts - prev_ts) if idx_pos >= 1 and prev_ts > 0 else 0,
                "total_in_tokens": tot_in,
                "output_tokens": out_t,
                "cost_usd": round(cost, 4),
            }
            if c.get("conv_title"):
                er_item["conv_title"] = str(c["conv_title"])
            if c.get("account"):
                er_item["account"] = str(c["account"])
            empty_retry_items.append(er_item)

        c["billing_flags"] = flags
        if flags:
            flagged_cnt += 1

        prev_total_in = tot_in
        prev_ts = ts
        prev_out = out_t
        prev_model = cur_model

    cache_mult = (
        round(total_actual_usd / total_ideal_usd, 2)
        if len(ordered_calls) >= 3 and total_in_all >= 60_000 and total_ideal_usd > 0.001
        else 1.0
    )

    return {
        "total_calls": len(ordered_calls),
        "anomaly_calls": flagged_cnt,
        "cache_bust_calls": cache_bust_cnt,
        "cache_bust_extra_usd": round(cache_bust_extra, 4),
        "empty_billed_calls": empty_cnt,
        "empty_billed_usd": round(empty_usd, 4),
        "rapid_retry_calls": retry_cnt,
        "extra_burn_usd": round(cache_bust_extra + empty_usd, 4),
        "cache_miss_mult": max(1.0, cache_mult),
        "cache_bust_items": list(reversed(cache_bust_items[-15:])),
        "empty_retry_items": list(reversed(empty_retry_items[-15:])),
    }


def merge_billing_diagnostics(diags: list[dict]) -> dict:
    if not diags:
        return {
            "total_calls": 0,
            "anomaly_calls": 0,
            "cache_bust_calls": 0,
            "cache_bust_extra_usd": 0.0,
            "empty_billed_calls": 0,
            "empty_billed_usd": 0.0,
            "rapid_retry_calls": 0,
            "extra_burn_usd": 0.0,
            "cache_miss_mult": 1.0,
            "cache_bust_items": [],
            "empty_retry_items": [],
        }
    tot_calls = sum(int(d.get("total_calls") or 0) for d in diags)
    weighted_mult = 1.0
    if tot_calls > 0:
        weighted_mult = round(
            sum(float(d.get("cache_miss_mult") or 1.0) * int(d.get("total_calls") or 0) for d in diags) / tot_calls,
            2,
        )
    cb_usd = sum(float(d.get("cache_bust_extra_usd") or 0.0) for d in diags)
    em_usd = sum(float(d.get("empty_billed_usd") or 0.0) for d in diags)
    cb_items: list[dict] = []
    er_items: list[dict] = []
    for d in diags:
        cb_items.extend(d.get("cache_bust_items") or [])
        er_items.extend(d.get("empty_retry_items") or [])
    cb_items.sort(key=lambda x: int(x.get("timestamp") or 0), reverse=True)
    er_items.sort(key=lambda x: int(x.get("timestamp") or 0), reverse=True)
    return {
        "total_calls": tot_calls,
        "anomaly_calls": sum(int(d.get("anomaly_calls") or 0) for d in diags),
        "cache_bust_calls": sum(int(d.get("cache_bust_calls") or 0) for d in diags),
        "cache_bust_extra_usd": round(cb_usd, 4),
        "empty_billed_calls": sum(int(d.get("empty_billed_calls") or 0) for d in diags),
        "empty_billed_usd": round(em_usd, 4),
        "rapid_retry_calls": sum(int(d.get("rapid_retry_calls") or 0) for d in diags),
        "extra_burn_usd": round(cb_usd + em_usd, 4),
        "cache_miss_mult": max(1.0, weighted_mult),
        "cache_bust_items": cb_items[:15],
        "empty_retry_items": er_items[:15],
    }


def aggregate_session(
    db_path: Path,
    rules: list[dict],
    include_swarm: bool = True,
    ledger: dict | None = None,
    account_mode: str = "combined",
    account_filter: str | None = None,
    catalog_file: str | Path | None = None,
) -> dict:
    aliases = load_model_catalog(catalog_file)
    allowed_set = resolve_account_filter_set(ledger, account_mode, account_filter)
    parsed = parse_db_events(db_path, aliases=aliases)
    fp_map = extract_db_fingerprints(db_path, aliases=aliases)
    events = parsed["events"]
    conv_id = db_path.stem
    summary = empty_bucket()
    by_model: dict[str, dict] = {}
    recent_calls: list[dict] = []
    self_fps: list[dict] = []
    session_accounts: list[str] = []

    started_at = 0
    updated_at = 0

    for ev in events:
        gen_idx, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
        ev_acc = event_account(ledger, conv_id, gen_idx)
        if ev_acc not in session_accounts:
            session_accounts.append(ev_acc)
        if not matches_account_filter(ev_acc, account_mode, account_filter, allowed_set):
            continue
        if started_at == 0 or ts < started_at:
            started_at = ts
        if ts > updated_at:
            updated_at = ts

        pricing = resolve_pricing(slug, rules, aliases)
        cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
        add_to_bucket(summary, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        mkey = disp or slug or "Unknown Model"
        mb = by_model.get(mkey)
        if mb is None:
            mb = empty_bucket()
            mb["display_name"] = mkey
            mb["model_id"] = slug
            mb["pricing"] = {
                "prefix": pricing["prefix"],
                "input": pricing["input"],
                "cache_read": pricing["cache_read"],
                "cache_write": pricing["cache_write"],
                "output": pricing["output"],
            }
            by_model[mkey] = mb
        add_to_bucket(mb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        call_fp = fp_map.get(gen_idx)
        if call_fp is None:
            call_fp = _build_call_fingerprint(
                req_ident=slug or mkey,
                resp_model="",
                exec_enum=0,
                m20_enum="",
                route_channel="gateway",
                dur_s=0.0,
                ttft_s=0.0,
                out_tok=out_tok,
                think_tok=think_tok,
                lookup=aliases,
            )
        call_fp["idx"] = gen_idx
        call_fp["timestamp"] = ts
        self_fps.append(call_fp)

        total_in = in_tok + cr_tok + cw_tok
        hit_rate = (cr_tok / total_in * 100.0) if total_in > 0 else 0.0
        recent_calls.append({
            "idx": gen_idx,
            "timestamp": ts,
            "account": ev_acc,
            "model_id": slug,
            "display_name": mkey,
            "input_tokens": in_tok,
            "cache_read_tokens": cr_tok,
            "cache_write_tokens": cw_tok,
            "output_tokens": out_tok,
            "thinking_tokens": think_tok,
            "response_tokens": resp_tok,
            "cache_hit_rate": round(hit_rate, 1),
            "cost_usd": round(cost, 6),
            "cache_savings_usd": round(savings, 6),
            "fingerprint": call_fp,
        })

    models_list = [finalize_bucket(b) for b in by_model.values()]
    models_list.sort(key=lambda x: x["cost_usd"], reverse=True)
    self_summary = finalize_bucket(summary)
    self_fp_summary = summarize_fingerprints(self_fps)
    self_billing = analyze_session_billing(recent_calls, rules, aliases)

    swarm_obj = None
    if include_swarm:
        member_ids, root_id, names_map = discover_swarm_tree(db_path)
        if len(member_ids) > 1:
            self_id = db_path.stem.lower()
            conv_dir = db_path.parent
            swarm_summary = empty_bucket()
            swarm_by_model: dict[str, dict] = {}
            members_out: list[dict] = []
            member_Payloads: list[tuple[str, str, bool, list[list], dict[int, dict]]] = []
            root_fp_summary: dict | None = None

            for mid in member_ids:
                mp = conv_dir / f"{mid}.db"
                if not mp.is_file():
                    continue
                is_root = mid == root_id
                display_role = "Coordinator" if is_root else (names_map.get(mid) or mid[:8])
                if mid == self_id:
                    m_sum = self_summary
                    m_models = [x["display_name"] for x in models_list]
                    m_events = [
                        ev for ev in events
                        if matches_account_filter(event_account(ledger, conv_id, ev[0]), account_mode, account_filter, allowed_set)
                    ]
                    m_fp_map = fp_map
                    if is_root:
                        root_fp_summary = self_fp_summary
                else:
                    try:
                        m_parsed = parse_db_events(mp, aliases=aliases)
                        m_fp_map = extract_db_fingerprints(mp, aliases=aliases)
                    except (sqlite3.Error, OSError):
                        continue
                    m_events = [
                        ev for ev in m_parsed["events"]
                        if matches_account_filter(event_account(ledger, mp.stem, ev[0]), account_mode, account_filter, allowed_set)
                    ]
                    mb_total = empty_bucket()
                    m_model_names: list[str] = []
                    m_fps_local: list[dict] = []
                    for ev in m_events:
                        e_idx, _, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
                        pricing = resolve_pricing(slug, rules, aliases)
                        cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
                        add_to_bucket(mb_total, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
                        mkey = disp or slug or "Unknown Model"
                        if mkey not in m_model_names:
                            m_model_names.append(mkey)
                        if e_idx in m_fp_map:
                            m_fps_local.append(m_fp_map[e_idx])
                    m_sum = finalize_bucket(mb_total)
                    m_models = m_model_names
                    if is_root:
                        root_fp_summary = summarize_fingerprints(m_fps_local)

                member_Payloads.append((mid, display_role, is_root, m_events, m_fp_map))

                for ev in m_events:
                    _, _, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
                    pricing = resolve_pricing(slug, rules, aliases)
                    cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
                    add_to_bucket(swarm_summary, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
                    mkey = disp or slug or "Unknown Model"
                    smb = swarm_by_model.get(mkey)
                    if smb is None:
                        smb = empty_bucket()
                        smb["display_name"] = mkey
                        smb["model_id"] = slug
                        smb["pricing"] = {
                            "prefix": pricing["prefix"],
                            "input": pricing["input"],
                            "cache_read": pricing["cache_read"],
                            "cache_write": pricing["cache_write"],
                            "output": pricing["output"],
                        }
                        swarm_by_model[mkey] = smb
                    add_to_bucket(smb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

                members_out.append({
                    "id": mid,
                    "name": display_role,
                    "is_root": is_root,
                    "is_current": mid == self_id,
                    "calls": m_sum["calls"],
                    "cost_usd": m_sum["cost_usd"],
                    "cache_savings_usd": m_sum["cache_savings_usd"],
                    "cache_hit_rate": m_sum["cache_hit_rate"],
                    "total_tokens": m_sum["total_tokens"],
                    "models": m_models[:3],
                })

            if len(members_out) > 1:
                root_tier = int((root_fp_summary or {}).get("primary_requested_tier") or 0)
                root_fam = str((root_fp_summary or {}).get("primary_requested_family") or "unknown")
                root_lbl = str((root_fp_summary or {}).get("primary_requested_label") or "Coordinator")
                swarm_fps: list[dict] = []
                swarm_recent: list[dict] = []
                swarm_bill_diags: list[dict] = []

                for mid, display_role, is_root, m_events, m_fp_map in member_Payloads:
                    member_ordered_calls: list[dict] = []
                    for ev in m_events:
                        e_idx, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
                        ev_acc = event_account(ledger, mid, e_idx)
                        pricing = resolve_pricing(slug, rules, aliases)
                        cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
                        mkey = disp or slug or "Unknown Model"
                        base_fp = m_fp_map.get(e_idx) or _build_call_fingerprint(
                            req_ident=slug or mkey,
                            resp_model="",
                            exec_enum=0,
                            m20_enum="",
                            route_channel="gateway",
                            dur_s=0.0,
                            ttft_s=0.0,
                            out_tok=out_tok,
                            think_tok=think_tok,
                            lookup=aliases,
                        )
                        sw_fp = dict(base_fp)
                        # If Coordinator is Pro/Neon/Carbon (Tier >= 3) and a child subagent ran Hydrogen/Flash,
                        # surface it as Swarm worker Hydrogen dilution in Whole-Swarm scope.
                        if (
                            not is_root
                            and root_tier >= 3
                            and sw_fp.get("executed_tier", 0) > 0
                            and sw_fp["executed_tier"] < root_tier
                            and sw_fp.get("executed_family") in ("hydrogen", "flash")
                            and not sw_fp.get("is_diluted")
                        ):
                            sw_fp["reasons"] = list(sw_fp.get("reasons") or []) + ["hydrogen_sub"]
                            sw_fp["is_worker_route"] = True
                            sw_fp["requested_family"] = root_fam
                            sw_fp["requested_label"] = root_lbl
                            sw_fp["requested_tier"] = root_tier
                            _recompute_fp_verdict(sw_fp)
                        sw_fp["idx"] = e_idx
                        sw_fp["timestamp"] = ts
                        swarm_fps.append(sw_fp)

                        total_in = in_tok + cr_tok + cw_tok
                        hit_rate = (cr_tok / total_in * 100.0) if total_in > 0 else 0.0
                        c_obj = {
                            "idx": e_idx,
                            "timestamp": ts,
                            "account": ev_acc,
                            "member_id": mid,
                            "member_name": display_role,
                            "model_id": slug,
                            "display_name": mkey,
                            "input_tokens": in_tok,
                            "cache_read_tokens": cr_tok,
                            "cache_write_tokens": cw_tok,
                            "output_tokens": out_tok,
                            "thinking_tokens": think_tok,
                            "response_tokens": resp_tok,
                            "cache_hit_rate": round(hit_rate, 1),
                            "cost_usd": round(cost, 6),
                            "cache_savings_usd": round(savings, 6),
                            "fingerprint": sw_fp,
                        }
                        member_ordered_calls.append(c_obj)
                        swarm_recent.append(c_obj)

                    swarm_bill_diags.append(analyze_session_billing(member_ordered_calls, rules, aliases))

                swarm_recent.sort(key=lambda c: (c["timestamp"], c["idx"]), reverse=True)
                members_out.sort(key=lambda x: (0 if x["is_root"] else 1, -x["cost_usd"], x["name"]))
                swarm_models_list = [finalize_bucket(b) for b in swarm_by_model.values()]
                swarm_models_list.sort(key=lambda x: x["cost_usd"], reverse=True)
                swarm_obj = {
                    "member_count": len(members_out),
                    "root_id": root_id,
                    "is_current_root": self_id == root_id,
                    "summary": finalize_bucket(swarm_summary),
                    "by_model": swarm_models_list,
                    "members": members_out,
                    "fingerprint_summary": summarize_fingerprints(swarm_fps),
                    "billing_diagnostics": merge_billing_diagnostics(swarm_bill_diags),
                    "recent_calls": swarm_recent[:80],
                }

    return {
        "conversation_id": db_path.stem,
        "title": parsed["title"],
        "started_at": started_at,
        "updated_at": updated_at,
        "account_mode": account_mode,
        "account_filter": account_filter or "all",
        "session_accounts": session_accounts,
        "summary": self_summary,
        "by_model": models_list,
        "fingerprint_summary": self_fp_summary,
        "billing_diagnostics": self_billing,
        "lmd_samples": extract_lmd_samples(
            db_path,
            aliases=aliases,
            ledger=ledger,
            account_mode=account_mode,
            account_filter=account_filter,
            allowed_set=allowed_set,
            conv_key=conv_id,
        ),
        "recent_calls": list(reversed(recent_calls[-80:])),
        "swarm": swarm_obj,
    }


def resolve_date_range(range_name: str, start_str: str | None, end_str: str | None) -> tuple[int, int, str | None, str | None]:
    """Return (start_ts, end_ts_exclusive, start_iso, end_iso) in local time."""
    today = date.today()
    r = (range_name or "7d").lower()

    if r == "today":
        s_date, e_date = today, today
    elif r == "7d":
        s_date, e_date = today - timedelta(days=6), today
    elif r == "30d":
        s_date, e_date = today - timedelta(days=29), today
    elif r == "custom":
        try:
            s_date = date.fromisoformat(start_str) if start_str else today - timedelta(days=6)
        except ValueError:
            s_date = today - timedelta(days=6)
        try:
            e_date = date.fromisoformat(end_str) if end_str else today
        except ValueError:
            e_date = today
        if s_date > e_date:
            s_date, e_date = e_date, s_date
    else:  # "all"
        return 0, 2**32, None, None

    start_dt = datetime(s_date.year, s_date.month, s_date.day, 0, 0, 0)
    end_dt = datetime(e_date.year, e_date.month, e_date.day, 0, 0, 0) + timedelta(days=1)
    return int(start_dt.timestamp()), int(end_dt.timestamp()), s_date.isoformat(), e_date.isoformat()


def load_disk_cache(cache_path: Path | None) -> dict:
    if not cache_path or not cache_path.is_file():
        return {"version": CACHE_SCHEMA_VERSION, "files": {}}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == CACHE_SCHEMA_VERSION and isinstance(data.get("files"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": CACHE_SCHEMA_VERSION, "files": {}}


def save_disk_cache(cache_path: Path | None, cache_data: dict) -> None:
    if not cache_path:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(cache_path) + ".tmp")
        tmp.write_text(json.dumps(cache_data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


def aggregate_history(
    conv_dir: Path,
    range_name: str,
    start_str: str | None,
    end_str: str | None,
    rules: list[dict],
    cache_path: Path | None,
    ledger: dict | None = None,
    account_mode: str = "combined",
    account_filter: str | None = None,
    extra_dirs: list[Path] | None = None,
    catalog_file: str | Path | None = None,
) -> dict:
    aliases = load_model_catalog(catalog_file)
    allowed_set = resolve_account_filter_set(ledger, account_mode, account_filter)
    start_ts, end_ts, start_iso, end_iso = resolve_date_range(range_name, start_str, end_str)
    disk_cache = load_disk_cache(cache_path)
    cached_files: dict = disk_cache["files"]
    cache_dirty = False

    summary = empty_bucket()
    by_model: dict[str, dict] = {}
    by_account: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    conv_rows: list[dict] = []

    db_sources = collect_db_sources(conv_dir, extra_dirs)
    live_cache_keys = {ck for ck, _, _ in db_sources}
    # Prune deleted DBs from cache
    for stale in [k for k in cached_files if k not in live_cache_keys]:
        del cached_files[stale]
        cache_dirty = True

    active_conversations = 0
    min_day: str | None = None
    max_day: str | None = None
    accs_meta = (ledger.get("accounts") or {}) if isinstance(ledger, dict) else {}

    for cache_key, tag, db_path in db_sources:
        stamp = db_stamp(db_path)
        entry = cached_files.get(cache_key)
        if entry is None or entry.get("stamp") != stamp:
            try:
                parsed = parse_db_events(db_path, aliases=aliases)
            except (sqlite3.Error, OSError):
                continue
            entry = {"stamp": stamp, "source": tag, "title": parsed["title"], "events": parsed["events"]}
            cached_files[cache_key] = entry
            cache_dirty = True

        conv_id = db_path.stem
        conv_key = conv_id if tag == "app" else f"{tag}:{conv_id}"
        conv_bucket = empty_bucket()
        conv_last_ts = 0
        conv_accounts: list[str] = []

        for ev in entry.get("events") or []:
            gen_idx, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
            if ts < start_ts or ts >= end_ts:
                continue
            ev_acc = event_account(ledger, conv_key, gen_idx)
            if not matches_account_filter(ev_acc, account_mode, account_filter, allowed_set):
                continue

            pricing = resolve_pricing(slug, rules, aliases)
            cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)

            add_to_bucket(summary, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
            add_to_bucket(conv_bucket, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
            if ev_acc not in conv_accounts:
                conv_accounts.append(ev_acc)
            if ts > conv_last_ts:
                conv_last_ts = ts

            ab = by_account.get(ev_acc)
            if ab is None:
                meta = accs_meta.get(ev_acc) if isinstance(accs_meta.get(ev_acc), dict) else {}
                ab = empty_bucket()
                ab["account"] = ev_acc
                ab["name"] = meta.get("name") or ""
                ab["alias"] = meta.get("alias") or ""
                ab["plan"] = display_plan_name(meta.get("plan"), meta.get("tier"))
                by_account[ev_acc] = ab
            add_to_bucket(ab, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

            mkey = disp or slug or "Unknown Model"
            mb = by_model.get(mkey)
            if mb is None:
                mb = empty_bucket()
                mb["display_name"] = mkey
                mb["model_id"] = slug
                mb["pricing"] = {
                    "prefix": pricing["prefix"],
                    "input": pricing["input"],
                    "cache_read": pricing["cache_read"],
                    "cache_write": pricing["cache_write"],
                    "output": pricing["output"],
                }
                by_model[mkey] = mb
            add_to_bucket(mb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

            day_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            if min_day is None or day_str < min_day:
                min_day = day_str
            if max_day is None or day_str > max_day:
                max_day = day_str
            dbkt = by_day.get(day_str)
            if dbkt is None:
                dbkt = empty_bucket()
                dbkt["date"] = day_str
                by_day[day_str] = dbkt
            add_to_bucket(dbkt, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        if conv_bucket["calls"] > 0:
            active_conversations += 1
            fin = finalize_bucket(conv_bucket)
            fin["conversation_id"] = conv_id
            fin["source"] = tag
            fin["title"] = entry.get("title") or conv_id[:8]
            fin["last_active"] = conv_last_ts
            fin["accounts"] = conv_accounts
            conv_rows.append(fin)

    if cache_dirty:
        save_disk_cache(cache_path, disk_cache)

    # Build continuous daily series when range is bounded and <= 90 days
    daily_list: list[dict] = []
    if start_iso and end_iso:
        s_d = date.fromisoformat(start_iso)
        e_d = date.fromisoformat(end_iso)
        span = (e_d - s_d).days + 1
        if 1 <= span <= 90:
            for offset in range(span):
                d_str = (s_d + timedelta(days=offset)).isoformat()
                if d_str in by_day:
                    daily_list.append(finalize_bucket(by_day[d_str]))
                else:
                    empty_d = finalize_bucket(empty_bucket())
                    empty_d["date"] = d_str
                    daily_list.append(empty_d)
        else:
            daily_list = [finalize_bucket(by_day[k]) for k in sorted(by_day)]
    else:
        daily_list = [finalize_bucket(by_day[k]) for k in sorted(by_day)]

    models_list = [finalize_bucket(b) for b in by_model.values()]
    models_list.sort(key=lambda x: x["cost_usd"], reverse=True)
    accounts_breakdown = [finalize_bucket(b) for b in by_account.values()]
    accounts_breakdown.sort(key=lambda x: (1 if x["account"] == UNASSIGNED_ACCOUNT else 0, -x["cost_usd"]))
    conv_rows.sort(key=lambda x: x["cost_usd"], reverse=True)

    fin_summary = finalize_bucket(summary)
    fin_summary["conversations"] = active_conversations
    fin_summary["total_databases"] = len(db_sources)

    return {
        "range": range_name,
        "start": start_iso or min_day,
        "end": end_iso or max_day,
        "account_mode": account_mode,
        "account_filter": account_filter or "all",
        "summary": fin_summary,
        "daily": daily_list,
        "by_model": models_list,
        "by_account": accounts_breakdown,
        "conversations": conv_rows[:100],
    }


def load_fp_cache(cache_path: Path | None) -> dict:
    if not cache_path or not cache_path.is_file():
        return {"version": FP_CACHE_SCHEMA_VERSION, "files": {}}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == FP_CACHE_SCHEMA_VERSION and isinstance(data.get("files"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"version": FP_CACHE_SCHEMA_VERSION, "files": {}}


def save_fp_cache(cache_path: Path | None, cache_data: dict) -> None:
    if not cache_path:
        return
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(str(cache_path) + ".tmp")
        tmp.write_text(json.dumps(cache_data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cache_path)
    except OSError:
        pass


def aggregate_fingerprints(
    conv_dir: Path,
    range_name: str,
    start_str: str | None,
    end_str: str | None,
    rules: list[dict],
    fp_cache_path: Path | None,
    ledger: dict | None = None,
    account_mode: str = "combined",
    account_filter: str | None = None,
    extra_dirs: list[Path] | None = None,
    catalog_file: str | Path | None = None,
) -> dict:
    """Aggregate 5-dimension degradation diagnostics & billing anomalies per account across conversations."""
    aliases = load_model_catalog(catalog_file)
    allowed_set = resolve_account_filter_set(ledger, account_mode, account_filter)
    start_ts, end_ts, start_iso, end_iso = resolve_date_range(range_name, start_str, end_str)
    fp_cache = load_fp_cache(fp_cache_path)
    cached_files: dict = fp_cache["files"]
    cache_dirty = False

    db_sources = collect_db_sources(conv_dir, extra_dirs)
    live_cache_keys = {ck for ck, _, _ in db_sources}
    for stale in [k for k in cached_files if k not in live_cache_keys]:
        del cached_files[stale]
        cache_dirty = True

    summary = empty_bucket()
    scoped_fps: list[dict] = []
    scoped_conv_calls: dict[str, list[dict]] = {}
    scoped_recent_calls: list[dict] = []
    scoped_conv_ids: set[str] = set()

    acct_fps: dict[str, list[dict]] = {}
    acct_conv_calls: dict[tuple[str, str], list[dict]] = {}
    acct_conv_ids: dict[str, set[str]] = {}
    accs_meta = (ledger.get("accounts") or {}) if isinstance(ledger, dict) else {}

    min_day: str | None = None
    max_day: str | None = None

    for cache_key, tag, db_path in db_sources:
        stamp = db_stamp(db_path)
        entry = cached_files.get(cache_key)
        if entry is None or entry.get("stamp") != stamp:
            try:
                parsed = parse_db_events(db_path, aliases=aliases)
                fp_map = extract_db_fingerprints(db_path, aliases=aliases)
            except (sqlite3.Error, OSError):
                continue
            entry = {
                "stamp": stamp,
                "source": tag,
                "title": parsed["title"],
                "events": parsed["events"],
                "fps": {str(k): v for k, v in fp_map.items()},
            }
            cached_files[cache_key] = entry
            cache_dirty = True

        conv_id = db_path.stem
        conv_key = conv_id if tag == "app" else f"{tag}:{conv_id}"
        conv_title = str(entry.get("title") or conv_id[:8])
        fp_by_idx: dict = entry.get("fps") or {}

        for ev in entry.get("events") or []:
            gen_idx, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
            if ts < start_ts or ts >= end_ts:
                continue
            ev_acc = event_account(ledger, conv_key, gen_idx)
            pricing = resolve_pricing(slug, rules, aliases)
            cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
            mkey = disp or slug or "Unknown Model"

            raw_fp = fp_by_idx.get(str(gen_idx))
            if isinstance(raw_fp, dict):
                call_fp = dict(raw_fp)
                if isinstance(raw_fp.get("reasons"), list):
                    call_fp["reasons"] = list(raw_fp["reasons"])
            else:
                call_fp = _build_call_fingerprint(
                    req_ident=slug or mkey,
                    resp_model="",
                    exec_enum=0,
                    m20_enum="",
                    route_channel="gateway",
                    dur_s=0.0,
                    ttft_s=0.0,
                    out_tok=out_tok,
                    think_tok=think_tok,
                    lookup=aliases,
                )
            call_fp["idx"] = gen_idx
            call_fp["timestamp"] = ts
            call_fp["account"] = ev_acc
            call_fp["conv_id"] = conv_id
            call_fp["conv_title"] = conv_title

            total_in = in_tok + cr_tok + cw_tok
            hit_rate = (cr_tok / total_in * 100.0) if total_in > 0 else 0.0
            c_obj = {
                "idx": gen_idx,
                "timestamp": ts,
                "account": ev_acc,
                "conv_id": conv_id,
                "conv_title": conv_title,
                "source": tag,
                "model_id": slug,
                "display_name": mkey,
                "input_tokens": in_tok,
                "cache_read_tokens": cr_tok,
                "cache_write_tokens": cw_tok,
                "output_tokens": out_tok,
                "thinking_tokens": think_tok,
                "response_tokens": resp_tok,
                "cache_hit_rate": round(hit_rate, 1),
                "cost_usd": round(cost, 6),
                "cache_savings_usd": round(savings, 6),
                "fingerprint": call_fp,
            }

            acct_fps.setdefault(ev_acc, []).append(call_fp)
            acct_conv_calls.setdefault((ev_acc, conv_key), []).append(dict(c_obj))
            acct_conv_ids.setdefault(ev_acc, set()).add(conv_key)

            if not matches_account_filter(ev_acc, account_mode, account_filter, allowed_set):
                continue

            add_to_bucket(summary, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
            scoped_fps.append(call_fp)
            scoped_conv_calls.setdefault(conv_key, []).append(c_obj)
            scoped_recent_calls.append(c_obj)
            scoped_conv_ids.add(conv_key)

            day_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
            if min_day is None or day_str < min_day:
                min_day = day_str
            if max_day is None or day_str > max_day:
                max_day = day_str

    if cache_dirty:
        save_fp_cache(fp_cache_path, fp_cache)

    scoped_fp_summary = summarize_fingerprints(scoped_fps)
    scoped_bill_diags = [
        analyze_session_billing(calls_in_conv, rules, aliases)
        for calls_in_conv in scoped_conv_calls.values()
        if calls_in_conv
    ]
    scoped_billing = merge_billing_diagnostics(scoped_bill_diags)

    by_account_list: list[dict] = []
    for acc_key, fps_list in acct_fps.items():
        afp = summarize_fingerprints(fps_list)
        acc_diags = [
            analyze_session_billing(cl, rules, aliases)
            for (a_k, _), cl in acct_conv_calls.items()
            if a_k == acc_key and cl
        ]
        abill = merge_billing_diagnostics(acc_diags)
        meta = accs_meta.get(acc_key) if isinstance(accs_meta.get(acc_key), dict) else {}
        by_account_list.append({
            "account": acc_key,
            "name": meta.get("name") or "",
            "alias": meta.get("alias") or "",
            "plan": display_plan_name(meta.get("plan"), meta.get("tier")),
            "calls": afp["total_calls"],
            "conversations": len(acct_conv_ids.get(acc_key) or set()),
            "dilution_rate_pct": afp["dilution_rate_pct"],
            "downgraded_calls": afp["downgraded_calls"],
            "suspect_calls": afp["suspect_calls"],
            "throttled_calls": afp["throttled_calls"],
            "speed_anomaly_calls": afp["speed_anomaly_calls"],
            "sig_verified_calls": afp["sig_verified_calls"],
            "sig_mismatch_calls": afp["sig_mismatch_calls"],
            "tink_sig_calls": afp["tink_sig_calls"],
            "anthropic_sig_calls": afp["anthropic_sig_calls"],
            "avg_think_pct": afp["avg_think_pct"],
            "avg_tok_per_sec": afp["avg_tok_per_sec"],
            "avg_decode_tok_per_sec": afp["avg_decode_tok_per_sec"],
            "orch_worker_calls": afp["orch_worker_calls"],
            "cache_bust_calls": abill["cache_bust_calls"],
            "cache_bust_extra_usd": abill["cache_bust_extra_usd"],
            "empty_billed_calls": abill["empty_billed_calls"],
            "rapid_retry_calls": abill["rapid_retry_calls"],
            "extra_burn_usd": abill["extra_burn_usd"],
            "primary_requested_label": afp["primary_requested_label"],
        })
    by_account_list.sort(key=lambda x: (1 if x["account"] == UNASSIGNED_ACCOUNT else 0, -x["calls"]))

    scoped_recent_calls.sort(key=lambda c: (c["timestamp"], c["idx"]), reverse=True)
    fin_summary = finalize_bucket(summary)
    fin_summary["conversations"] = len(scoped_conv_ids)
    fin_summary["total_databases"] = len(db_sources)

    return {
        "range": range_name,
        "start": start_iso or min_day,
        "end": end_iso or max_day,
        "account_mode": account_mode,
        "account_filter": account_filter or "all",
        "summary": fin_summary,
        "fingerprint_summary": scoped_fp_summary,
        "billing_diagnostics": scoped_billing,
        "by_account": by_account_list,
        "recent_calls": scoped_recent_calls[:80],
    }


def load_all_cached_events(
    conv_dir: Path,
    cache_path: Path | None,
    extra_dirs: list[Path] | None = None,
    aliases: dict[str, tuple[str, str]] | None = None,
) -> tuple[list[tuple[str, list]], int]:
    """Load all (conv_key, event) pairs across primary and extra conversation DBs using the incremental disk cache."""
    disk_cache = load_disk_cache(cache_path)
    cached_files: dict = disk_cache["files"]
    cache_dirty = False

    db_sources = collect_db_sources(conv_dir, extra_dirs)
    live_cache_keys = {ck for ck, _, _ in db_sources}
    for stale in [k for k in cached_files if k not in live_cache_keys]:
        del cached_files[stale]
        cache_dirty = True

    all_events: list[tuple[str, list]] = []
    for cache_key, tag, db_path in db_sources:
        stamp = db_stamp(db_path)
        entry = cached_files.get(cache_key)
        if entry is None or entry.get("stamp") != stamp:
            try:
                parsed = parse_db_events(db_path, aliases=aliases)
            except (sqlite3.Error, OSError):
                continue
            entry = {"stamp": stamp, "source": tag, "title": parsed["title"], "events": parsed["events"]}
            cached_files[cache_key] = entry
            cache_dirty = True
        conv_key = db_path.stem if tag == "app" else f"{tag}:{db_path.stem}"
        for ev in entry.get("events") or []:
            all_events.append((conv_key, ev))

    if cache_dirty:
        save_disk_cache(cache_path, disk_cache)

    return all_events, len(db_sources)


def _norm_model_key(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "").strip().lower()).strip("-")


THIRD_PARTY_TOKEN_RE = re.compile(
    r"(?:^|-)(?:3p|claude|opus|sonnet|haiku|anthropic|gpt-oss|openai|gpt-4\w*|gpt-5\w*|model-placeholder-m40[0-5])(?:$|-)"
)


def is_third_party_model(slug: str, disp: str, aliases: dict[str, tuple[str, str]] | None = None) -> bool:
    """Return True if the model belongs to Antigravity's Claude / GPT-OSS 3P quota pool."""
    canon = normalize_model_slug(slug, aliases)
    for candidate in (canon, slug, disp):
        nk = _norm_model_key(candidate)
        if nk and THIRD_PARTY_TOKEN_RE.search(nk):
            return True
    return False


def _event_matches_prefixes(
    slug: str,
    disp: str,
    norm_prefixes: list[str],
    aliases: dict[str, tuple[str, str]] | None = None,
) -> bool:
    if not norm_prefixes:
        return True
    canon = normalize_model_slug(slug, aliases)
    ns = _norm_model_key(canon or slug)
    nd = _norm_model_key(disp)
    if ("claude" in norm_prefixes or "gpt-oss" in norm_prefixes) and is_third_party_model(canon or slug, disp, aliases):
        if "claude" in norm_prefixes and re.search(r"(?:^|-)(?:claude|opus|sonnet|haiku|anthropic)(?:$|-)", f"{ns}-{nd}"):
            return True
        if "gpt-oss" in norm_prefixes and re.search(r"(?:^|-)(?:gpt-oss|openai|gpt)(?:$|-)", f"{ns}-{nd}"):
            return True
    for p in norm_prefixes:
        if not p:
            continue
        if (ns and (ns == p or ns.startswith(p + "-") or ns.startswith(p))) or (
            nd and (nd == p or nd.startswith(p + "-") or nd.startswith(p))
        ):
            return True
    return False


def aggregate_quota_windows(
    conv_dir: Path,
    windows_spec: list[dict],
    rules: list[dict],
    cache_path: Path | None,
    now_ts: int | None = None,
    ledger: dict | None = None,
    account_mode: str = "combined",
    account_filter: str | None = None,
    extra_dirs: list[Path] | None = None,
    catalog_file: str | Path | None = None,
) -> dict:
    """Compute spent USD and estimated quota limit for 5h / 1week windows and model pools."""
    now = int(now_ts if now_ts is not None else datetime.now().timestamp())
    aliases = load_model_catalog(catalog_file)
    allowed_set = resolve_account_filter_set(ledger, account_mode, account_filter)
    accs_meta = (ledger.get("accounts") or {}) if isinstance(ledger, dict) else {}
    all_events, total_dbs = load_all_cached_events(conv_dir, cache_path, extra_dirs=extra_dirs, aliases=aliases)

    results: dict[str, dict] = {}
    for spec in windows_spec:
        wid = str(spec.get("id") or "5h")
        duration = max(60, int(spec.get("duration_sec") or (18000 if wid == "5h" else 604800)))
        raw_next = spec.get("next_reset_ts")
        next_reset = int(raw_next) if raw_next is not None and int(raw_next) > 0 else None
        raw_min_start = spec.get("min_start_ts")
        min_start_ts = int(raw_min_start) if raw_min_start is not None and int(raw_min_start) > 0 else None
        raw_base_ts = spec.get("baseline_ts")
        baseline_ts = int(raw_base_ts) if raw_base_ts is not None and int(raw_base_ts) > 0 else None
        raw_base_pct = spec.get("baseline_pct")
        baseline_pct = float(raw_base_pct) if raw_base_pct is not None else None
        source = str(spec.get("source") or "rolling")
        pool = str(spec.get("pool") or "").strip().lower()
        try:
            party_size = max(1, min(10, int(spec.get("party_size") or 1)))
        except (TypeError, ValueError):
            party_size = 1
        raw_learned_cap = spec.get("learned_cap_usd")
        learned_cap_usd = float(raw_learned_cap) if raw_learned_cap is not None and float(raw_learned_cap) > 0 else None
        raw_manual_cap = spec.get("manual_cap_usd")
        manual_cap_usd = float(raw_manual_cap) if raw_manual_cap is not None and float(raw_manual_cap) > 0 else None
        raw_prefixes = spec.get("model_prefixes")
        norm_prefixes = [_norm_model_key(p) for p in raw_prefixes if p] if isinstance(raw_prefixes, list) else []
        raw_excludes = spec.get("exclude_prefixes")
        norm_excludes = [_norm_model_key(p) for p in raw_excludes if p] if isinstance(raw_excludes, list) else []

        # If a configured reset timestamp is in the past, roll it forward by multiples of duration.
        if next_reset is not None and next_reset <= now:
            steps_fwd = ((now - next_reset) // duration) + 1
            next_reset = next_reset + steps_fwd * duration

        if next_reset is not None:
            last_reset = next_reset - duration
            anchored = True
            remaining_sec = max(0, next_reset - now)
        else:
            last_reset = now - duration
            anchored = False
            remaining_sec = None

        early_reset = False
        if min_start_ts is not None and min_start_ts > last_reset and min_start_ts <= now:
            last_reset = min_start_ts
            early_reset = True

        # Allow a 10s grace buffer on anchored window starts (when not an early reset) so the
        # triggering generation turn isn't dropped by 1-3s client/server clock skew or RTT.
        window_start_cutoff = (last_reset - 10) if (anchored and not early_reset) else last_reset

        raw_used = spec.get("used_pct")
        used_pct = None
        if raw_used is not None:
            try:
                used_pct = max(0.0, min(100.0, float(raw_used)))
            except (TypeError, ValueError):
                used_pct = None

        bucket = empty_bucket()
        cli_calls = 0
        cli_cost_usd = 0.0
        post_base_cost = 0.0
        pre_base_cost = 0.0
        first_ev_ts = 0
        last_ev_ts = 0
        by_model: dict[str, dict] = {}
        by_member: dict[str, dict] = {}

        for cid, ev in all_events:
            gen_idx, ts, slug, disp, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok = ev
            if ts < window_start_cutoff or ts > now + 10:
                continue
            ev_acc = event_account(ledger, cid, gen_idx)
            if not matches_account_filter(ev_acc, account_mode, account_filter, allowed_set):
                continue
            if pool in ("claude", "3p"):
                if not is_third_party_model(slug, disp, aliases):
                    continue
            elif pool == "gemini":
                if is_third_party_model(slug, disp, aliases):
                    continue
            else:
                if norm_prefixes and not _event_matches_prefixes(slug, disp, norm_prefixes, aliases):
                    continue
                if norm_excludes and _event_matches_prefixes(slug, disp, norm_excludes, aliases):
                    continue
            pricing = resolve_pricing(slug, rules, aliases)
            cost, savings = compute_cost(in_tok, cr_tok, cw_tok, out_tok, pricing)
            add_to_bucket(bucket, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)
            ab = by_member.get(ev_acc)
            if ab is None:
                meta = accs_meta.get(ev_acc) if isinstance(accs_meta.get(ev_acc), dict) else {}
                ab = {"account": ev_acc, "alias": meta.get("alias") or "", "calls": 0, "cost_usd": 0.0}
                by_member[ev_acc] = ab
            ab["calls"] += 1
            ab["cost_usd"] += cost
            if cid.startswith("cli:"):
                cli_calls += 1
                cli_cost_usd += cost
            if first_ev_ts == 0 or ts < first_ev_ts:
                first_ev_ts = ts
            if ts > last_ev_ts:
                last_ev_ts = ts
            if baseline_ts is not None and baseline_ts >= last_reset:
                if ts >= baseline_ts:
                    post_base_cost += cost
                else:
                    pre_base_cost += cost

            mkey = disp or slug or "Unknown Model"
            mb = by_model.get(mkey)
            if mb is None:
                mb = empty_bucket()
                mb["display_name"] = mkey
                mb["model_id"] = slug
                by_model[mkey] = mb
            add_to_bucket(mb, in_tok, cr_tok, cw_tok, out_tok, think_tok, resp_tok, cost, savings)

        fin = finalize_bucket(bucket)
        spent_usd = fin["cost_usd"]
        peer_est_spent_usd = round(spent_usd * (party_size - 1), 4)
        pool_est_spent_usd = round(spent_usd * party_size, 4)
        est_total_usd = None
        est_remaining_usd = None
        per_person_remaining_usd = None
        est_method = "shared" if party_size > 1 else "window"
        low_confidence = False

        has_delta = False
        delta_pct = 0.0
        delta_total = 0.0
        sym_total = 0.0
        observed_cap_usd: float | None = None
        if used_pct is not None and used_pct > 0 and spent_usd > 0:
            sym_total = (spent_usd * party_size) / (used_pct / 100.0)
            has_delta = (
                baseline_ts is not None
                and baseline_pct is not None
                and baseline_pct >= 2.0
                and pre_base_cost < 0.01
                and (used_pct - baseline_pct) >= 2.0
                and post_base_cost > 0
            )
            if has_delta:
                delta_pct = used_pct - float(baseline_pct or 0.0)
                delta_total = post_base_cost / (delta_pct / 100.0)
                observed_cap_usd = max(sym_total, delta_total) if party_size > 1 else delta_total
            else:
                observed_cap_usd = sym_total

        if manual_cap_usd is not None and manual_cap_usd > 0:
            est_total_usd = round(manual_cap_usd, 4)
            est_method = "manual_cap"
            low_confidence = False
            if used_pct is not None:
                if used_pct > 0:
                    pool_est_spent_usd = round(est_total_usd * (used_pct / 100.0), 4)
                    peer_est_spent_usd = round(max(0.0, pool_est_spent_usd - spent_usd), 4) if (party_size > 1 or spent_usd == 0) else 0.0
                else:
                    pool_est_spent_usd = spent_usd
                    peer_est_spent_usd = 0.0
                est_remaining_usd = round(max(0.0, est_total_usd * (1.0 - used_pct / 100.0)), 4)
            else:
                est_remaining_usd = round(max(0.0, est_total_usd - pool_est_spent_usd), 4)
            per_person_remaining_usd = round(est_remaining_usd / party_size, 4)
        elif used_pct is not None and used_pct > 0:
            if spent_usd > 0 and observed_cap_usd is not None:
                chosen_total = observed_cap_usd
                if has_delta:
                    if party_size > 1:
                        est_method = "delta" if delta_total >= sym_total else "shared"
                        low_confidence = (delta_pct < 5.0) if delta_total >= sym_total else True
                    else:
                        est_method = "delta"
                        low_confidence = delta_pct < 5.0
                else:
                    low_confidence = used_pct < 5.0 or party_size > 1

                est_total_usd = round(chosen_total, 4)
                if party_size > 1:
                    pool_est_spent_usd = round(est_total_usd * (used_pct / 100.0), 4)
                    peer_est_spent_usd = round(max(0.0, pool_est_spent_usd - spent_usd), 4)
                    est_remaining_usd = round(max(0.0, est_total_usd - pool_est_spent_usd), 4)
                else:
                    pool_est_spent_usd = spent_usd
                    peer_est_spent_usd = 0.0
                    est_remaining_usd = round(max(0.0, est_total_usd * (1.0 - used_pct / 100.0)), 4) if est_method == "delta" else round(max(0.0, est_total_usd - spent_usd), 4)
                per_person_remaining_usd = round(est_remaining_usd / party_size, 4)
            elif learned_cap_usd is not None and learned_cap_usd > 0:
                # 0 local calls in this cycle, but server reports used_pct > 0 (co-rider / another device used the pool)
                est_total_usd = round(learned_cap_usd, 4)
                pool_est_spent_usd = round(est_total_usd * (used_pct / 100.0), 4)
                peer_est_spent_usd = pool_est_spent_usd
                est_remaining_usd = round(max(0.0, est_total_usd - pool_est_spent_usd), 4)
                per_person_remaining_usd = round(est_remaining_usd / party_size, 4)
                est_method = "learned_cap"
                low_confidence = True
        elif used_pct == 0 and learned_cap_usd is not None and learned_cap_usd > 0:
            # Idle 0% cycle: surface learned reference cap & full remaining budget instead of blank `--`
            est_total_usd = round(learned_cap_usd, 4)
            pool_est_spent_usd = spent_usd
            peer_est_spent_usd = 0.0
            est_remaining_usd = round(max(0.0, est_total_usd - spent_usd), 4)
            per_person_remaining_usd = round(est_remaining_usd / party_size, 4)
            est_method = "learned_cap"
            low_confidence = True

        # Detect server-side quota over-consumption / multiplier bugs (e.g. 2x-10x drain or uncached quota billing)
        if manual_cap_usd and manual_cap_usd > 0:
            ref_cap_usd = manual_cap_usd
            ref_cap_source = "manual"
        elif learned_cap_usd and learned_cap_usd > 0:
            ref_cap_usd = learned_cap_usd
            ref_cap_source = "learned"
        else:
            ref_cap_usd = None
            ref_cap_source = "none"
        eff_pct_span = delta_pct if (has_delta and party_size == 1) else (used_pct or 0.0)
        burn_multiplier: float | None = None
        burn_status = "calibrating"
        suspect_uncached_billing = False
        if (
            ref_cap_usd is not None
            and observed_cap_usd is not None
            and observed_cap_usd > 0
            and eff_pct_span >= 5.0
            and (account_mode != "combined" or manual_cap_usd is not None)
        ):
            burn_multiplier = round(ref_cap_usd / observed_cap_usd, 2)
            if burn_multiplier >= 1.6 and fin["cache_savings_usd"] > spent_usd * 0.8 and used_pct and used_pct > 0:
                uncached_obs = ((spent_usd + fin["cache_savings_usd"]) * party_size) / (used_pct / 100.0)
                if 0.60 * ref_cap_usd <= uncached_obs <= 1.65 * ref_cap_usd:
                    suspect_uncached_billing = True
            if burn_multiplier >= 1.65 and eff_pct_span >= 6.0:
                burn_status = "spike"
            elif burn_multiplier >= 1.35 and eff_pct_span >= 6.0:
                burn_status = "elevated"
            else:
                burn_status = "normal"

        effective_span = max(1, (next_reset - last_reset) if next_reset is not None else duration)
        elapsed_sec = max(0, now - last_reset)
        elapsed_pct = round(min(100.0, max(0.0, elapsed_sec / effective_span * 100.0)), 1)
        burn_usd_per_hour = round(spent_usd / max(elapsed_sec / 3600.0, 0.1), 4) if spent_usd > 0 and elapsed_sec >= 60 else 0.0
        est_exhaust_sec = None
        if anchored and used_pct is not None and used_pct >= 1.0 and elapsed_sec >= 120 and used_pct < 100.0:
            pct_per_sec = used_pct / elapsed_sec
            if pct_per_sec > 0:
                sec_left = int(round((100.0 - used_pct) / pct_per_sec))
                if remaining_sec is not None and sec_left < remaining_sec:
                    est_exhaust_sec = max(0, sec_left)

        models_list = [finalize_bucket(b) for b in by_model.values()]
        models_list.sort(key=lambda x: x["cost_usd"], reverse=True)
        members_list = [
            {"account": m["account"], "alias": m["alias"], "calls": m["calls"], "cost_usd": round(m["cost_usd"], 6)}
            for m in by_member.values()
        ]
        members_list.sort(key=lambda x: -x["cost_usd"])

        results[wid] = {
            "id": wid,
            "duration_sec": duration,
            "party_size": party_size,
            "source": source,
            "anchored": anchored,
            "early_reset": early_reset,
            "est_method": est_method,
            "last_reset_ts": last_reset,
            "next_reset_ts": next_reset,
            "remaining_sec": remaining_sec,
            "elapsed_pct": elapsed_pct,
            "burn_usd_per_hour": burn_usd_per_hour,
            "est_exhaust_sec": est_exhaust_sec,
            "used_pct": round(used_pct, 2) if used_pct is not None else None,
            "remaining_pct": round(100.0 - used_pct, 2) if used_pct is not None else None,
            "spent_usd": spent_usd,
            "peer_est_spent_usd": peer_est_spent_usd,
            "pool_est_spent_usd": pool_est_spent_usd,
            "cli_calls": cli_calls,
            "cli_cost_usd": round(cli_cost_usd, 6),
            "est_total_usd": est_total_usd,
            "ref_cap_usd": round(ref_cap_usd, 4) if ref_cap_usd is not None else None,
            "ref_cap_source": ref_cap_source,
            "observed_cap_usd": round(observed_cap_usd, 4) if observed_cap_usd is not None else None,
            "burn_multiplier": burn_multiplier,
            "burn_status": burn_status,
            "suspect_uncached_billing": suspect_uncached_billing,
            "uncached_equiv_usd": round(spent_usd + fin["cache_savings_usd"], 4),
            "has_delta": bool(has_delta),
            "baseline_pct": round(float(baseline_pct), 2) if baseline_pct is not None else None,
            "delta_pct": round(delta_pct, 2) if has_delta else None,
            "post_base_usd": round(post_base_cost, 4) if has_delta else None,
            "manual_cap_usd": round(manual_cap_usd, 4) if manual_cap_usd is not None else None,
            "est_remaining_usd": est_remaining_usd,
            "per_person_remaining_usd": per_person_remaining_usd,
            "low_confidence": low_confidence,
            "summary": fin,
            "by_account": members_list,
            "by_model": models_list[:8],
        }

    return {
        "now_ts": now,
        "total_databases": total_dbs,
        "account_mode": account_mode,
        "account_filter": account_filter or "all",
        "windows": results,
    }


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Antigravity usage, token metering, cache hit & USD cost analytics.")
    parser.add_argument(
        "--mode",
        choices=("session", "history", "fingerprint", "pricing", "quota", "sync-ledger", "claim-unassigned", "set-alias", "save-family-group"),
        required=True,
    )
    parser.add_argument("--db", help="Conversation .db path (for session mode)")
    parser.add_argument("--conversations-dir", help="Directory containing conversation .db files (for history/quota mode)")
    parser.add_argument("--extra-conversations-dir", action="append", default=[], help="Additional conversation .db directories (e.g. agy CLI)")
    parser.add_argument("--range", default="7d", help="today | 7d | 30d | all | custom")
    parser.add_argument("--start", default=None, help="Custom start date YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="Custom end date YYYY-MM-DD")
    parser.add_argument("--windows-json", default=None, help="JSON list of quota window specs (for quota mode)")
    parser.add_argument("--pricing-file", default=None, help="Path to user pricing overrides JSON")
    parser.add_argument("--model-catalog", default=None, help="Path to live model-catalog.json from Language Server")
    parser.add_argument("--cache-file", default=None, help="Path to parsed DB cache JSON")
    parser.add_argument("--ledger-file", default=None, help="Path to account attribution ledger JSON")
    parser.add_argument("--account-mode", default="combined", choices=("combined", "account"))
    parser.add_argument("--account-filter", default=None, help="Target account email or __unassigned__ or all")
    parser.add_argument("--account-email", default="", help="Currently active account email (for sync/claim/alias)")
    parser.add_argument("--account-name", default="", help="Currently active account display name")
    parser.add_argument("--account-alias", default="", help="User-defined nickname for an account")
    parser.add_argument("--account-plan", default="", help="Currently active account plan name")
    parser.add_argument("--account-tier", default="", help="Currently active account tier name")
    parser.add_argument("--relay-override", default="0", help="1 when Relay/API mode is forced ON")
    parser.add_argument("--group-id", default="fg_default", help="Family group ID")
    parser.add_argument("--group-name", default="家庭组", help="Family group display name")
    parser.add_argument("--group-members", default="", help="Comma-separated member emails for family group")
    parser.add_argument("--clear-group", default="0", help="1 to dissolve the specified family group")
    args = parser.parse_args()

    rules = load_pricing(args.pricing_file)
    ledger_path = Path(args.ledger_file).expanduser() if args.ledger_file else None
    conv_dir = Path(args.conversations_dir).expanduser() if args.conversations_dir else (Path.home() / ".gemini" / "antigravity" / "conversations")
    extra_dirs = [Path(p).expanduser() for p in (args.extra_conversations_dir or []) if p]
    cache_path = Path(args.cache_file).expanduser() if args.cache_file else None
    catalog_path = Path(args.model_catalog).expanduser() if args.model_catalog else None

    if args.mode == "pricing":
        print(json.dumps({"rules": rules, "defaults": DEFAULT_PRICING}))
        return

    if args.mode == "sync-ledger":
        result = sync_ledger(
            conv_dir,
            cache_path,
            ledger_path,
            account_email=args.account_email,
            account_name=args.account_name,
            account_plan=args.account_plan,
            account_tier=args.account_tier,
            extra_dirs=extra_dirs,
            catalog_file=catalog_path,
            relay_override=str(args.relay_override).strip() in ("1", "true", "yes"),
        )
        print(json.dumps(result))
        return

    if args.mode == "claim-unassigned":
        result = claim_unassigned(ledger_path, args.account_email)
        print(json.dumps(result))
        return

    if args.mode == "set-alias":
        result = set_account_alias(ledger_path, args.account_email, args.account_alias)
        print(json.dumps(result))
        return

    if args.mode == "save-family-group":
        result = save_family_group(
            ledger_path,
            args.group_id,
            args.group_name,
            args.group_members,
            clear=str(args.clear_group).strip() in ("1", "true", "yes"),
        )
        print(json.dumps(result))
        return

    ledger = load_ledger(ledger_path) if ledger_path else None

    if args.mode == "session":
        if not args.db:
            raise SystemExit("--db is required for session mode")
        db_path = Path(args.db).expanduser()
        if not db_path.is_file():
            raise SystemExit(f"Conversation database not found: {db_path}")
        result = aggregate_session(
            db_path,
            rules,
            ledger=ledger,
            account_mode=args.account_mode,
            account_filter=args.account_filter,
            catalog_file=catalog_path,
        )
        print(json.dumps(result))
        return

    if args.mode == "quota":
        default_windows = [
            {"id": "5h", "duration_sec": 18000, "next_reset_ts": None, "used_pct": None, "source": "rolling"},
            {"id": "1w", "duration_sec": 604800, "next_reset_ts": None, "used_pct": None, "source": "rolling"},
        ]
        try:
            windows_spec = json.loads(args.windows_json) if args.windows_json else default_windows
        except json.JSONDecodeError:
            windows_spec = default_windows
        result = aggregate_quota_windows(
            conv_dir,
            windows_spec,
            rules,
            cache_path,
            ledger=ledger,
            account_mode=args.account_mode,
            account_filter=args.account_filter,
            extra_dirs=extra_dirs,
            catalog_file=catalog_path,
        )
        print(json.dumps(result))
        return

    if args.mode == "fingerprint":
        result = aggregate_fingerprints(
            conv_dir,
            args.range,
            args.start,
            args.end,
            rules,
            cache_path,
            ledger=ledger,
            account_mode=args.account_mode,
            account_filter=args.account_filter,
            extra_dirs=extra_dirs,
            catalog_file=catalog_path,
        )
        print(json.dumps(result))
        return

    result = aggregate_history(
        conv_dir,
        args.range,
        args.start,
        args.end,
        rules,
        cache_path,
        ledger=ledger,
        account_mode=args.account_mode,
        account_filter=args.account_filter,
        extra_dirs=extra_dirs,
        catalog_file=catalog_path,
    )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
