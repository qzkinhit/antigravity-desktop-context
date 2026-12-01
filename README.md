# antigravity-desktop-context

A **Context Usage** side panel for the **Antigravity 2.0 desktop app**, based on the Antigravity CLI's `/context` command.

In contrast to other context monitors, which estimate usage from the conversation's transcript (roughly one token per four characters) and sort it into categories of their own, this panel reads the token breakdown that Antigravity records for every model call, the same data the CLI's `/context` uses. The accounting is ported from the CLI binary itself, so the categories, totals, checkpoints and files match `agy /context` on the same conversation, and the context window and model name come live from the app's model catalog.

![The agy CLI's built-in /context next to the Context Usage panel in the Antigravity 2.0 desktop app, on the same conversation](docs/img/cli-vs-panel.png)

## Fork Enhancements / 增强特性

Based on [`dimitr-io/antigravity-desktop-context`](https://github.com/dimitr-io/antigravity-desktop-context) and [`MaJingyiFighting/antigravity-desktop-context`](https://github.com/MaJingyiFighting/antigravity-desktop-context), this fork adds precision metering algorithms and multi-account workflows:

- **512K Real Compaction Budget (512K 真实压缩阈值)**: Prioritizes each conversation's actual `request_budget` (`512,000` tokens on Gemini 4) over the 1M catalog ceiling, displays both the compaction budget and native model window, and warns when approaching auto-compaction (`≥80%`).
- **Dual-Mode Multi-Account & Relay Station (`按账号` / `混合全部` + `⚡ 中转站 / API`)**:
  - **Per-Account mode**: Incrementally attributes every generation call `(conversation_id, gen_idx)` to the active Google account, isolates manual quota calibrations per account, and caches offline quota snapshots so you can inspect Account A even while logged into Account B.
  - **Relay / API mode (`⚡ 中转`)**: Toggle `⚡ 中转` (or sign out to use an API relay/proxy) so relay calls are cleanly isolated in the `中转站 / API` bucket without skewing Google subscription quota estimates; unassigned/relay calls can be transferred to any account email anytime.
  - **Account Nicknames & Screenshot Privacy Mask (`✎ 备注` + `🙈 打码`)**: Label accounts (e.g. `Main Pro`, `Student`) and mask email addresses (`ab***@gmail.com`) in one click before sharing screenshots.
  - **Combined mode**: Aggregates usage across all accounts and relays with a **By Account** breakdown in History.
- **Precision Quota & Cost Algorithms (精准计费与额度算法)**:
  - **Authoritative Two-Pool Quota Sync (`Gemini` vs `Claude / GPT-OSS`)**: Directly parses `RetrieveUserQuotaSummary` buckets (`gemini-5h`, `gemini-weekly`, `3p-5h`, `3p-weekly`) so Gemini and third-party (Claude Opus / Sonnet / GPT-OSS) 5-hour and 1-week limits never collide, and canonicalizes internal placeholder/Vertex IDs (`MODEL_PLACEHOLDER_M400..M405`, `1400..1405`, `1026`, `@default`, `-maas`) plus step completion timestamps so long-thinking Opus turns are never missed.
  - **Turn-level Orchestrator pricing**: Bills Planner turns (Neon / Carbon / Argon) and Executor turns (`gemini-flash-worker` / Hydrogen) at their true per-turn model rates instead of flat wrapper fallbacks, using completion-step timestamps for exact window boundary attribution.
  - **Unified Desktop + `agy` CLI scanning with independent CLI multi-account OAuth attribution**: Automatically scans `~/.gemini/antigravity-cli/conversations` alongside Desktop conversations and parses `antigravity-cli/log/cli-*.log` OAuth entries (`applyAuthResult` / `authenticated successfully as`) so even when Desktop is signed into Account A while `agy` CLI runs under Account B or C, every CLI session is attributed to its exact Google account.
  - **Per-Window (`5h` vs `1w`) Family / Co-Rider Estimator & Optional Reference Cap (`1人 / 2人 / 3人 / 4人`)**: Independently set active co-rider count (`1..4`) for **5-hour** vs **1-week** windows (e.g., `5h = 1` when only you are awake right now, while `1w = 2` for a shared 2-person Family Group), and optionally lock a reference USD total limit on any individual card while keeping live `%` sync.
  - **Surprise early-reset detection & marginal delta slope (`提前重置` + `增量校准`)**: Detects spontaneous global quota resets (`used_pct` drops mid-cycle) to trim stale pre-reset spend, switches to marginal delta slope (`Δspent / Δ%`) when prior off-device usage existed, and shows live burn rate (`$/h`) and exhaustion forecasts.
  - **Zero-Token 5-Dimension Nerf & Quota Over-Billing Diagnostics (`降智分析` · `0 额外 Token 消耗`)**: Dedicated **Nerf Check (`降智分析`)** tab inspecting 100% local SQLite records (zero probe API requests, zero quota spent) across (1) backend routing/Hydrogen substitution (`response_model` + `#enum`), (2) same-ID thinking throttling / zero-CoT streaks (`思考归零 / 连续思考缩水`), (3) physical bandwidth & pure post-TTFT streaming decode `tok/s` weight-swap anomalies (`氢速异常` / `纯解码 tok/s`), (4) cryptographic `thought_signature` verification (Google Tink AEAD vs Anthropic Base64 signature), and (5) **Quota Drain & Over-Billing Bug Audit (`额度多倍扣费排查`)** catching prompt cache-busting spikes (`5~15x`), 0-output billed timeouts, rapid retry loops, and server-side `2x~6x` quota burn multipliers (including uncached quota-deduction bugs).
  - **Built-In `Ikaleio/lm-detector` 78-Model Statistical Blind Fingerprinter (`78 模型统计指纹盲测`)**: Zero-dependency port of [`Ikaleio/lm-detector`](https://github.com/Ikaleio/lm-detector) (`shared-detector-v2`, 751-D Hellinger + Ordered-Blocks + Position-Kernel + Markov Sequence-Transition + SVD Nuisance Projection + Temperature-Calibrated Softmax over 78 models including `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-argon`, `gemini-4-hydrogen`, `claude-opus-4.6..5.5`, `deepseek-v3.2..v4.1`, `qwen`, `glm`, `kimi`, `gpt-5..6.2`). Generates anti-pattern `1..355` challenges on demand, auto-extracts & scores replies directly from the open chat DB (or scores pasted replies from external relays/APIs), and flags cross-vendor relay substitution (`Claude→DeepSeek`) or stealth tier downgrades (`Neon/Opus→Hydrogen/Haiku`).
  - **Built-In GitHub Auto-Update & UI Hot-Reload (`自动更新`)**: Periodically fetches `origin/main` in the background, fast-forwards clean git installs (`git pull --ff-only`) without touching local user data, and hot-reloads the panel UI & Python parsers automatically (with a one-click version / auto-update toggle in the top bar).
- **6-Tab Navigation & Dedicated Session Spend Launcher (`上下文` · `当前会话` · `降智分析` · `限额进度` · `历史统计` · `会话消耗`)**: Browse, search, filter (`App` / `CLI`), and sort (`By Cost` / `Recent`) conversations in a dedicated **Session Spend** tab with one-click jump to any Desktop conversation (`agy -r <id>` auto-copied for CLI sessions), export breakdowns to UTF-8 CSV, and switch between **中文 / English** live.

## Installation

Requires the Antigravity 2.0 desktop app, Git, and Python 3 on your `PATH` (`python`, `py` or `python3`).

1. Clone this repository into your Antigravity plugins folder:

   ```bash
   # macOS / Linux
   git clone https://github.com/qzkinhit/antigravity-desktop-context.git ~/.gemini/config/plugins/desktop-context
   ```

   ```powershell
   # Windows (PowerShell)
   git clone https://github.com/qzkinhit/antigravity-desktop-context.git "$HOME\.gemini\config\plugins\desktop-context"
   ```

2. Restart Antigravity, open **Customizations → Installed**, and turn **Context Usage** on.
3. Open a conversation and open **Context Usage** in the right-side panel.

Updates are checked and pulled automatically from GitHub in the background (`Auto-update: ON` by default via the top-right version badge), or you can click **Check now / Update now** anytime.

## What it shows

The report follows the CLI's `/context` (`cli/model.ContextModel` in agy 1.4.4), ported from the CLI binary:

- **Header**: model name, used/limit tokens and percentage.
- **Usage grid**: each dot is 1% of the context window. Segments, in order: system (prompt + tools + overhead), user messages, agent responses, tool calls, customizations, then free space. Every non-empty segment gets at least one dot.
- **Token usage**: `User messages`, `Agent responses` and `Tool calls` always show; `System messages`, `System prompt`, `System tools`, `System overhead`, `Rules`, `Skills`, `Subagents`, `Legacy workflows`, `Workflows`, `Plugins` and `MCP tools` show only when non-zero. Then `Free space`, and the `Checkpoint buffer` (tokens in checkpoint steps, not counted in usage).
- **Before the first reply, or right after a compaction**: per-step estimates, like the CLI ("Estimated usage (awaiting generation)" / "Estimated after compaction · updates next turn").
- **Checkpoints**: the active checkpoint and how many older ones were summarized.
- **Files**: knowledge and artifact files written by the agent, skill files it opened (with the tokens those steps cost), and the auto-loaded system folders, including the workspace's `.agents/` folders.


## How it works

```
plugin.json               plugin manifest
sidecars/context/
  sidecar.json            registers the side panel (runs main.mjs with Antigravity's Node)
  main.mjs                backend: serves the panel and /api/report
  index.html              the panel (inline CSS and JS)
  context_report.py       the parser
tests/                    parser tests
```

- The panel gets the open conversation's ID and workspace folders from Antigravity's sidecar bridge and asks the backend for a report every 3 seconds.
- The backend runs `context_report.py --json` on the conversation's database (`~/.gemini/antigravity/conversations/<id>.db`, opened read-only), but only when the database has changed. Otherwise it returns the cached report.
- On startup and every 10 minutes, the backend asks the app's language server for its model catalog (`GetAvailableModels`), so the context window and model name come from the app, like in the CLI. If that call fails, the parser falls back to a built-in table (Gemini 1,048,576 · Claude 5.5 1,000,000 · Claude 4.6 250,000 · GPT-OSS 131,072 tokens).

The context window shown is the model's native window, as in the CLI. Each request also has a smaller budget (usually 256,000 tokens): once a conversation passes it, the app trims older history even though the window is larger ([details](https://github.com/lmxxf/antigravity-context-fix)). The parser's `--json` output reports it as `request_budget_tokens`.

## Command line and testing

The parser also runs on its own. It prints the CLI's text report:

```bash
# The most recently active desktop conversation
python sidecars/context/context_report.py

# A specific conversation, with its workspace
python sidecars/context/context_report.py --conversation-id <uuid> --workspace /path/to/workspace

# Any conversation database, e.g. one from the agy CLI; --json for structured output
python sidecars/context/context_report.py --db ~/.gemini/antigravity-cli/conversations/<uuid>.db
```

The test suite needs only the Python standard library. It builds synthetic conversation databases and checks the report end to end:

```bash
python -m unittest discover tests
```

To compare against the real CLI, open a conversation in `agy`, run `/context`, then run the parser with `--db` on the same conversation. The CLI logs the open conversation's ID in `~/.gemini/antigravity-cli/cli.log`, on the latest `Starting conversation update stream for <uuid>` line. The categories, totals, checkpoints and file lists should match.

## License

[MIT](LICENSE)
