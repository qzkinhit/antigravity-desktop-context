// Sidecar backend for the Context Usage panel.
//
// Serves the panel and a /api/report endpoint that runs context_report.py (the
// same parser as the /context skill) on the open conversation's database. The
// model's context window and display name come from the app's live model
// catalog (GetAvailableModels), like the agy CLI.

import { execFile } from 'node:child_process';
import { existsSync, mkdirSync, readFileSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';

const HERE = dirname(fileURLToPath(import.meta.url));
const SCRIPT = join(HERE, 'context_report.py');
const USAGE_SCRIPT = join(HERE, 'usage_stats.py');
const GEMINI_DIR = process.env.ANTIGRAVITY_GEMINI_DIR || join(homedir(), '.gemini');
const CONVERSATIONS = join(GEMINI_DIR, 'antigravity', 'conversations');
const CLI_CONVERSATIONS = join(GEMINI_DIR, 'antigravity-cli', 'conversations');
const DATA_DIR = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || join(HERE, '.data');
const CATALOG_PATH = join(DATA_DIR, 'model-catalog.json');
const PRICING_PATH = join(DATA_DIR, 'pricing.json');
const USAGE_CACHE_PATH = join(DATA_DIR, 'usage-cache.json');
const QUOTA_CONFIG_PATH = join(DATA_DIR, 'quota-config.json');
const LEDGER_PATH = join(DATA_DIR, 'account-ledger.json');
const SNAPSHOTS_PATH = join(DATA_DIR, 'account-snapshots.json');
const RELAY_CONFIG_PATH = join(DATA_DIR, 'relay-config.json');
const CATALOG_TTL_MS = 10 * 60 * 1000;
const QUOTA_TTL_MS = 30 * 1000;
const LEDGER_SYNC_TTL_MS = 8 * 1000;
const LEDGER_BG_INTERVAL_MS = 15 * 1000;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

const app = new SidecarApp();

// --- python -------------------------------------------------------------------

const PYTHON_CANDIDATES = process.platform === 'win32'
  ? [['python', []], ['py', ['-3']], ['python3', []]]
  : [['python3', []], ['python', []]];
let python = null;

function run(cmd, args, timeout = 20000) {
  return new Promise((resolve, reject) => {
    execFile(cmd, args, {
      timeout,
      maxBuffer: 16 * 1024 * 1024,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
      windowsHide: true,
    }, (err, stdout, stderr) => (err ? reject(new Error((stderr || err.message).trim())) : resolve(stdout)));
  });
}

async function findPython() {
  if (python) return python;
  for (const [cmd, pre] of PYTHON_CANDIDATES) {
    try {
      const out = await run(cmd, [...pre, '--version'], 5000);
      if (/^Python 3\./.test(out.trim())) {
        python = { cmd, pre };
        return python;
      }
    } catch { /* try the next candidate */ }
  }
  throw new Error('Python 3 not found. Install it from python.org and restart Antigravity.');
}

// --- live model catalog -------------------------------------------------------

let catalogFetchedAt = 0;

function lsRequest(method, body) {
  const addr = (process.env.ANTIGRAVITY_LS_ADDRESS || '').trim();
  const csrf = (process.env.ANTIGRAVITY_CSRF_TOKEN || '').trim();
  if (!addr || !csrf) return Promise.reject(new Error('no language server address'));
  const base = new URL(addr.startsWith('http') ? addr : `http://${addr}`);
  const data = JSON.stringify(body);
  const transport = base.protocol === 'https:' ? https : http;
  return new Promise((resolve, reject) => {
    const req = transport.request({
      hostname: base.hostname,
      port: base.port,
      path: `/exa.language_server_pb.LanguageServerService/${method}`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Connect-Protocol-Version': '1',
        'x-codeium-csrf-token': csrf,
        'Content-Length': Buffer.byteLength(data),
      },
      timeout: 5000,
      rejectUnauthorized: false,
    }, (res) => {
      let text = '';
      res.on('data', (chunk) => { text += chunk; });
      res.on('end', () => {
        if (res.statusCode < 200 || res.statusCode >= 300) {
          reject(new Error(`${method}: HTTP ${res.statusCode}`));
          return;
        }
        try { resolve(JSON.parse(text)); } catch (e) { reject(e); }
      });
    });
    req.on('timeout', () => req.destroy(new Error(`${method}: timeout`)));
    req.on('error', reject);
    req.end(data);
  });
}

async function refreshCatalog() {
  if (Date.now() - catalogFetchedAt < CATALOG_TTL_MS && existsSync(CATALOG_PATH)) return;
  catalogFetchedAt = Date.now();
  try {
    const resp = await lsRequest('GetAvailableModels', { metadata: { ideName: 'antigravity', extensionName: 'antigravity' } });
    const models = resp?.response?.models || resp?.models || {};
    const catalog = {};
    for (const [id, m] of Object.entries(models)) {
      const maxTokens = Number(m?.maxTokens) || 0;
      if (maxTokens > 0) catalog[id] = { maxTokens, displayName: m.displayName || '' };
    }
    if (Object.keys(catalog).length) {
      mkdirSync(DATA_DIR, { recursive: true });
      writeFileSync(CATALOG_PATH, JSON.stringify(catalog));
    }
  } catch (err) {
    console.error('[context] model catalog unavailable, using built-in limits:', err.message);
  }
}

// --- report -------------------------------------------------------------------

const cache = new Map(); // conversationId -> { key, report }

function workspacePath(uri) {
  if (!uri || !uri.startsWith('file:')) return '';
  let p = decodeURIComponent(uri.replace(/^file:\/\//, ''));
  if (/^\/[A-Za-z]:/.test(p)) p = p.slice(1);
  return p;
}

function fileStamp(path) {
  try {
    const s = statSync(path);
    return `${s.mtimeMs}:${s.size}`;
  } catch {
    return '-';
  }
}

async function report(conversationId, workspaceUri) {
  if (!UUID.test(conversationId || '')) {
    return { error: 'no-conversation' };
  }
  const db = join(CONVERSATIONS, `${conversationId}.db`);
  if (!existsSync(db)) {
    return { error: 'no-database' };
  }
  await refreshCatalog();
  const workspace = workspacePath(workspaceUri);
  const key = [fileStamp(db), fileStamp(`${db}-wal`), workspace, fileStamp(CATALOG_PATH)].join('|');
  const cached = cache.get(conversationId);
  if (cached && cached.key === key) return cached.report;

  const { cmd, pre } = await findPython();
  const args = [...pre, SCRIPT, '--db', db, '--json'];
  if (existsSync(CATALOG_PATH)) args.push('--model-catalog', CATALOG_PATH);
  if (workspace) args.push('--workspace', workspace);
  const out = await run(cmd, args);
  const result = { ...JSON.parse(out), updatedAt: new Date().toISOString() };
  cache.set(conversationId, { key, report: result });
  return result;
}

const sessionUsageCache = new Map(); // cacheKey -> { key, fetchedAt, data }

let ledgerLock = Promise.resolve();
let lastLedgerSyncAt = 0;
let lastLedgerSummary = null;

function withLedgerLock(fn) {
  const next = ledgerLock.then(fn, fn);
  ledgerLock = next.then(() => {}, () => {});
  return next;
}

function readSnapshots() {
  if (!existsSync(SNAPSHOTS_PATH)) return {};
  try {
    const raw = JSON.parse(readFileSync(SNAPSHOTS_PATH, 'utf8'));
    return raw && typeof raw === 'object' ? raw : {};
  } catch {
    return {};
  }
}

function readRelayOverride() {
  if (!existsSync(RELAY_CONFIG_PATH)) return false;
  try {
    const raw = JSON.parse(readFileSync(RELAY_CONFIG_PATH, 'utf8'));
    return Boolean(raw && raw.relay_override);
  } catch {
    return false;
  }
}

function writeRelayOverride(enabled) {
  try {
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(RELAY_CONFIG_PATH, JSON.stringify({ relay_override: Boolean(enabled) }, null, 2));
  } catch { /* ignore */ }
}

function writeAccountSnapshot(email, snap) {
  if (!email) return;
  try {
    const all = readSnapshots();
    const prev = all[email] || {};
    const earlyResets = { ...(prev.early_resets || {}) };
    const baselines = { ...(prev.baselines || {}) };
    const nowSec = snap.saved_at || Math.floor(Date.now() / 1000);
    const trackWindow = (wid, prevItem, curItem) => {
      if (!curItem) return;
      if (prevItem && prevItem.used_pct != null && curItem.used_pct != null) {
        const prevReset = prevItem.next_reset_ts || 0;
        const prevSaved = prev.saved_at || 0;
        const naturalRollover = prevReset > 0 && prevReset <= nowSec && prevSaved < prevReset;
        if (!naturalRollover && prevItem.used_pct - curItem.used_pct >= 3.0) {
          earlyResets[wid] = nowSec;
          delete baselines[wid];
        }
      }
      if (curItem.used_pct != null) {
        const curReset = curItem.next_reset_ts || 0;
        const b = baselines[wid];
        if (!b || (curReset && b.next_reset_ts && Math.abs(curReset - b.next_reset_ts) > 600) || curItem.used_pct < (b.pct ?? 0)) {
          baselines[wid] = { next_reset_ts: curReset, pct: curItem.used_pct, ts: nowSec };
        }
      }
    };
    trackWindow('gemini-5h', prev.group_signals?.gemini?.live5h, snap.group_signals?.gemini?.live5h);
    trackWindow('gemini-1w', prev.detected_weekly, snap.detected_weekly);
    trackWindow('claude-5h', prev.group_signals?.claude?.live5h, snap.group_signals?.claude?.live5h);

    all[email] = { ...snap, early_resets: earlyResets, baselines };
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(SNAPSHOTS_PATH, JSON.stringify(all, null, 2));
  } catch { /* ignore */ }
}

function extraConvArgs() {
  return existsSync(CLI_CONVERSATIONS) ? ['--extra-conversations-dir', CLI_CONVERSATIONS] : [];
}

async function syncAccountLedger(force = false) {
  return withLedgerLock(async () => {
    const live = await fetchLiveQuota(force);
    const relayOverride = readRelayOverride();
    const rawEmail = live.account?.email || '';
    const stampEmail = relayOverride ? '' : rawEmail;
    const changedAccount = Boolean(
      lastLedgerSummary && (
        (rawEmail && lastLedgerSummary.logged_in_account !== rawEmail)
        || Boolean(lastLedgerSummary.relay_override) !== relayOverride
      ),
    );
    if (!force && !changedAccount && lastLedgerSummary && Date.now() - lastLedgerSyncAt < LEDGER_SYNC_TTL_MS && existsSync(LEDGER_PATH)) {
      return { live, ledger: lastLedgerSummary };
    }
    const { cmd, pre } = await findPython();
    const args = [
      ...pre,
      USAGE_SCRIPT,
      '--mode', 'sync-ledger',
      '--conversations-dir', CONVERSATIONS,
      ...extraConvArgs(),
      '--cache-file', USAGE_CACHE_PATH,
      '--ledger-file', LEDGER_PATH,
      '--account-email', stampEmail,
      '--account-name', stampEmail ? (live.account?.name || '') : '',
      '--account-plan', stampEmail ? (live.plan || '') : '',
      '--account-tier', stampEmail ? (live.account?.tier || '') : '',
    ];
    const out = await run(cmd, args, 30000);
    const parsed = JSON.parse(out);
    parsed.relay_override = relayOverride;
    parsed.logged_in_account = rawEmail;
    if (relayOverride) parsed.active_account = '__unassigned__';
    lastLedgerSummary = parsed;
    lastLedgerSyncAt = Date.now();
    return { live, ledger: lastLedgerSummary };
  });
}

async function setAccountAlias(targetEmail, alias) {
  return withLedgerLock(async () => {
    const live = await fetchLiveQuota(false);
    const target = (targetEmail || live.account?.email || '').trim().toLowerCase();
    if (!target) throw new Error('No account email specified.');
    const { cmd, pre } = await findPython();
    const args = [
      ...pre,
      USAGE_SCRIPT,
      '--mode', 'set-alias',
      '--ledger-file', LEDGER_PATH,
      '--account-email', target,
      '--account-alias', String(alias || '').trim(),
    ];
    const out = await run(cmd, args, 10000);
    lastLedgerSummary = JSON.parse(out);
    lastLedgerSyncAt = Date.now();
    return lastLedgerSummary;
  });
}

async function claimUnassignedEvents(targetEmail = '') {
  return withLedgerLock(async () => {
    const live = await fetchLiveQuota(false);
    const target = (targetEmail || live.account?.email || '').trim().toLowerCase();
    if (!target) throw new Error('No active account email detected.');
    const { cmd, pre } = await findPython();
    const args = [
      ...pre,
      USAGE_SCRIPT,
      '--mode', 'claim-unassigned',
      '--ledger-file', LEDGER_PATH,
      '--account-email', target,
    ];
    const out = await run(cmd, args, 15000);
    lastLedgerSummary = JSON.parse(out);
    lastLedgerSyncAt = Date.now();
    sessionUsageCache.clear();
    return lastLedgerSummary;
  });
}

function resolveAccountScope(accountMode, requestedAccount, activeEmail) {
  const mode = accountMode === 'account' ? 'account' : 'combined';
  const req = String(requestedAccount || '').trim().toLowerCase();
  const active = String(activeEmail || '').trim().toLowerCase();
  const target = mode === 'account' ? (req && req !== 'all' ? req : (active || 'all')) : 'all';
  return { mode, target, active };
}

async function sessionUsage(conversationId, accountMode = 'combined', requestedAccount = '') {
  if (!UUID.test(conversationId || '')) {
    return { error: 'no-conversation' };
  }
  const db = join(CONVERSATIONS, `${conversationId}.db`);
  if (!existsSync(db)) {
    return { error: 'no-database' };
  }
  const { live, ledger } = await syncAccountLedger(false);
  const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
  const { mode, target, active } = resolveAccountScope(accountMode, requestedAccount, defaultActive);
  const cacheSlot = `${conversationId}|${mode}|${target}`;
  const key = [fileStamp(db), fileStamp(`${db}-wal`), fileStamp(PRICING_PATH), fileStamp(LEDGER_PATH)].join('|');
  const cached = sessionUsageCache.get(cacheSlot);
  if (cached && cached.key === key) {
    const isSwarm = Boolean(cached.data?.swarm);
    if (!isSwarm || Date.now() - (cached.fetchedAt || 0) < 15000) {
      return { ...cached.data, accounts_summary: ledger };
    }
  }

  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'session',
    '--db', db,
    '--ledger-file', LEDGER_PATH,
    '--account-mode', mode,
    '--account-filter', target,
  ];
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args);
  const result = {
    ...JSON.parse(out),
    active_account: active,
    accounts_summary: ledger,
    updatedAt: new Date().toISOString(),
  };
  sessionUsageCache.set(cacheSlot, { key, fetchedAt: Date.now(), data: result });
  return result;
}

async function historyUsage(range, start, end, accountMode = 'combined', requestedAccount = '') {
  const validRange = ['today', '7d', '30d', 'all', 'custom'].includes(range) ? range : '7d';
  const { live, ledger } = await syncAccountLedger(false);
  const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
  const { mode, target, active } = resolveAccountScope(accountMode, requestedAccount, defaultActive);
  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'history',
    '--conversations-dir', CONVERSATIONS,
    ...extraConvArgs(),
    '--range', validRange,
    '--cache-file', USAGE_CACHE_PATH,
    '--ledger-file', LEDGER_PATH,
    '--account-mode', mode,
    '--account-filter', target,
  ];
  if (validRange === 'custom') {
    if (ISO_DATE.test(start || '')) args.push('--start', start);
    if (ISO_DATE.test(end || '')) args.push('--end', end);
  }
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args, 30000);
  return {
    ...JSON.parse(out),
    active_account: active,
    accounts_summary: ledger,
    updatedAt: new Date().toISOString(),
  };
}

async function getPricing() {
  const { cmd, pre } = await findPython();
  const args = [...pre, USAGE_SCRIPT, '--mode', 'pricing'];
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args);
  return JSON.parse(out);
}

async function savePricing(body) {
  const payload = typeof body === 'string' ? JSON.parse(body) : (body || {});
  if (payload.reset) {
    if (existsSync(PRICING_PATH)) unlinkSync(PRICING_PATH);
    sessionUsageCache.clear();
    return getPricing();
  }
  const rules = Array.isArray(payload.rules) ? payload.rules : [];
  const cleaned = rules
    .filter((r) => r && typeof r.prefix === 'string' && r.prefix.trim())
    .map((r) => ({
      prefix: r.prefix.trim().toLowerCase(),
      label: String(r.label || r.prefix).trim(),
      input: Math.max(0, Number(r.input) || 0),
      cache_read: Math.max(0, Number(r.cache_read) || 0),
      cache_write: Math.max(0, Number(r.cache_write) || 0),
      output: Math.max(0, Number(r.output) || 0),
    }));
  mkdirSync(DATA_DIR, { recursive: true });
  writeFileSync(PRICING_PATH, JSON.stringify({ rules: cleaned }, null, 2));
  sessionUsageCache.clear();
  return getPricing();
}

// --- quota & limits -----------------------------------------------------------

let liveQuotaCache = { fetchedAt: 0, data: null };

function parseIsoSec(val) {
  if (!val) return null;
  if (typeof val === 'number' && Number.isFinite(val)) {
    return val > 1e12 ? Math.floor(val / 1000) : Math.floor(val);
  }
  if (typeof val === 'object' && val.seconds != null) {
    const s = Number(val.seconds);
    return Number.isFinite(s) && s > 0 ? Math.floor(s) : null;
  }
  const ms = Date.parse(String(val));
  return Number.isFinite(ms) && ms > 0 ? Math.floor(ms / 1000) : null;
}

function classifyWindow(resetSec, nowSec, hint = '') {
  const h = String(hint || '').toLowerCase();
  if (h.includes('week') || h.includes('7d') || h.includes('1w')) return '1w';
  if (h.includes('5h') || h.includes('short') || h.includes('hour')) return '5h';
  if (!resetSec) return null;
  const delta = resetSec - nowSec;
  if (delta <= 0) return null;
  if (delta <= 6 * 3600) return '5h';
  if (delta <= 8 * 86400) return '1w';
  return null;
}

function toPctFromRemaining(raw, isPercentHint = false) {
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) return null;
  if (n > 1 || (isPercentHint && n > 1)) {
    const clamped = Math.max(0, Math.min(100, n));
    return { remaining_pct: Number(clamped.toFixed(2)), used_pct: Number((100 - clamped).toFixed(2)) };
  }
  const clamped = Math.max(0, Math.min(1, n));
  return { remaining_pct: Number((clamped * 100).toFixed(2)), used_pct: Number(((1 - clamped) * 100).toFixed(2)) };
}

function toPctFromUsed(raw, isPercentHint = false) {
  const n = Number(raw);
  if (!Number.isFinite(n) || n < 0) return null;
  if (n > 1 || (isPercentHint && n > 1)) {
    const clamped = Math.max(0, Math.min(100, n));
    return { used_pct: Number(clamped.toFixed(2)), remaining_pct: Number((100 - clamped).toFixed(2)) };
  }
  const clamped = Math.max(0, Math.min(1, n));
  return { used_pct: Number((clamped * 100).toFixed(2)), remaining_pct: Number(((1 - clamped) * 100).toFixed(2)) };
}

function extractQuotaItem(q, label, modelId, nowSec, hint = '', priority = 1) {
  if (!q || typeof q !== 'object') return null;
  let pcts = null;
  if (q.remainingFraction != null) pcts = toPctFromRemaining(q.remainingFraction, false);
  else if (q.remaining_fraction != null) pcts = toPctFromRemaining(q.remaining_fraction, false);
  else if (q.remainingPercentage != null) pcts = toPctFromRemaining(q.remainingPercentage, true);
  else if (q.remaining_percentage != null) pcts = toPctFromRemaining(q.remaining_percentage, true);
  else if (q.remainingPercent != null) pcts = toPctFromRemaining(q.remainingPercent, true);
  else if (q.remaining_percent != null) pcts = toPctFromRemaining(q.remaining_percent, true);
  else if (q.usedFraction != null) pcts = toPctFromUsed(q.usedFraction, false);
  else if (q.used_fraction != null) pcts = toPctFromUsed(q.used_fraction, false);
  else if (q.usedPercentage != null) pcts = toPctFromUsed(q.usedPercentage, true);
  else if (q.used_percentage != null) pcts = toPctFromUsed(q.used_percentage, true);

  const resetSec = parseIsoSec(
    q.resetTime || q.reset_time || q.nextResetTime || q.next_reset_time
    || q.refreshTime || q.refresh_time || q.nextRefreshTime || q.next_refresh_time
    || q.resetsAt || q.resets_at || q.refreshesAt || q.refreshes_at,
  );
  if (!pcts && resetSec == null) return null;
  const win = classifyWindow(resetSec, nowSec, hint || q.windowType || q.window || q.period || q.name || '');
  const isWeeklyHint = /week|7d|1w/i.test(`${hint} ${q.windowType || ''} ${q.window || ''} ${q.period || ''}`);
  return {
    label: label || modelId || (isWeeklyHint ? 'Weekly Limit' : 'Account'),
    model_id: modelId || '',
    used_pct: pcts ? pcts.used_pct : null,
    remaining_pct: pcts ? pcts.remaining_pct : null,
    next_reset_ts: resetSec,
    window: win,
    priority: isWeeklyHint ? Math.max(priority, 2) : priority,
  };
}

function walkQuotaTree(node, path, nowSec, pushItem, depth = 0) {
  if (!node || typeof node !== 'object' || depth > 8) return;
  if (Array.isArray(node)) {
    node.forEach((el, i) => walkQuotaTree(el, `${path}[${i}]`, nowSec, pushItem, depth + 1));
    return;
  }
  const keys = Object.keys(node);
  const label = node.label || node.displayName || node.display_name || node.name || '';
  const mid = node.modelOrAlias?.model || node.modelId || node.model_id || '';
  const isAccountPath = !/clientModelConfigs|models\./i.test(path);
  const basePriority = isAccountPath ? 2 : 1;

  // Check for explicit weekly sibling fields on the same object
  const wRemKey = keys.find((k) => /^weekly.*(remain|fraction|percent)/i.test(k));
  const wResetKey = keys.find((k) => /^weekly.*(reset|refresh)/i.test(k));
  if (wRemKey || wResetKey) {
    const pcts = wRemKey ? toPctFromRemaining(node[wRemKey], /percent/i.test(wRemKey)) : null;
    const resetSec = wResetKey ? parseIsoSec(node[wResetKey]) : null;
    if (pcts || resetSec) {
      pushItem({
        label: label || 'Weekly Limit',
        model_id: mid,
        used_pct: pcts ? pcts.used_pct : null,
        remaining_pct: pcts ? pcts.remaining_pct : null,
        next_reset_ts: resetSec,
        window: '1w',
        priority: 3,
      });
    }
  }

  // Check if this node itself is a quota-like object
  const hasQuotaField = keys.some((k) => /(remaining|used)(Fraction|Percent|Percentage|_fraction|_percent|_percentage)|(reset|refresh)(Time|_time|At|_at)/i.test(k));
  if (hasQuotaField) {
    const item = extractQuotaItem(node, label || path.split('.').slice(-2).join('.'), mid, nowSec, path, basePriority);
    if (item) pushItem(item);
  }

  for (const k of keys) {
    if (/token|secret|password|email|avatar|key|prompt|instruction|system/i.test(k)) continue;
    // Skip per-model config subtrees (already parsed explicitly into modelItems / pools)
    if (/^(?:clientModelConfigs|cascadeModelConfigData|models|modelConfigs|groupedModels)$/i.test(k)) continue;
    const v = node[k];
    if (v && typeof v === 'object') {
      walkQuotaTree(v, path ? `${path}.${k}` : k, nowSec, pushItem, depth + 1);
    }
  }
}

function stripThinkingTier(label) {
  return String(label || '')
    .replace(/\s*\((?:low|medium|high|xhigh|minimal|standard|fast|thinking)\)\s*$/i, '')
    .trim();
}

function isInternalTabModel(label, modelId) {
  const s = `${label || ''} ${modelId || ''}`.toLowerCase();
  return /(?:^|[\s/])tab[_-]/.test(s);
}

function quotaGroupForModel(label, modelId) {
  const s = `${label || ''} ${modelId || ''}`.toLowerCase();
  if (s.includes('claude') || s.includes('oss')) return 'claude';
  return 'gemini';
}

function buildGroupLiveSignals(modelItems) {
  const groups = {
    gemini: { families: new Set(), live5h: null, live1w: null },
    claude: { families: new Set(), live5h: null, live1w: null },
  };
  const pickBetter = (cur, cand) => {
    if (!cur) return cand;
    const curUsed = (cur.used_pct ?? 0) > 0 ? 1 : 0;
    const candUsed = (cand.used_pct ?? 0) > 0 ? 1 : 0;
    if (candUsed !== curUsed) return candUsed > curUsed ? cand : cur;
    if ((cand.used_pct ?? -1) !== (cur.used_pct ?? -1)) {
      return (cand.used_pct ?? -1) > (cur.used_pct ?? -1) ? cand : cur;
    }
    return (cand.next_reset_ts ?? Infinity) < (cur.next_reset_ts ?? Infinity) ? cand : cur;
  };
  for (const m of modelItems) {
    const gid = quotaGroupForModel(m.label, m.model_id);
    const g = groups[gid];
    const fam = stripThinkingTier(m.label) || m.label || m.model_id;
    if (fam && !/^orchestrator/i.test(fam)) g.families.add(fam);
    if (m.window === '5h' && (m.next_reset_ts || m.used_pct != null)) {
      g.live5h = pickBetter(g.live5h, m);
    }
  }
  return {
    gemini: { families: [...groups.gemini.families], live5h: groups.gemini.live5h },
    claude: { families: [...groups.claude.families], live5h: groups.claude.live5h },
  };
}

async function fetchLiveQuota(force = false) {
  if (!force && liveQuotaCache.data && Date.now() - liveQuotaCache.fetchedAt < QUOTA_TTL_MS) {
    return liveQuotaCache.data;
  }
  const nowSec = Math.floor(Date.now() / 1000);
  const meta = { metadata: { ideName: 'antigravity', extensionName: 'antigravity' } };
  const [userStatusResp, availResp, quotaSummaryResp] = await Promise.all([
    lsRequest('GetUserStatus', meta).catch(() => null),
    lsRequest('GetAvailableModels', meta).catch(() => null),
    lsRequest('RetrieveUserQuotaSummary', meta).catch(() => null),
  ]);

  const items = [];
  const modelItems = [];
  const seenKey = new Set();
  const seenModelKey = new Set();
  const pushItem = (it, isModel = false) => {
    if (!it) return;
    const k = `${it.label}|${it.window || ''}|${it.next_reset_ts || ''}|${it.used_pct ?? ''}`;
    if (!seenKey.has(k)) {
      seenKey.add(k);
      items.push(it);
    }
    if (isModel && it.label && !isInternalTabModel(it.label, it.model_id)) {
      const mk = `${it.model_id || it.label}|${it.next_reset_ts || ''}`;
      if (!seenModelKey.has(mk)) {
        seenModelKey.add(mk);
        modelItems.push(it);
      }
    }
  };

  let planName = '';
  let accountEmail = '';
  let accountName = '';
  let accountTier = '';
  const us = userStatusResp?.userStatus || userStatusResp?.response?.userStatus || userStatusResp;
  if (us && typeof us === 'object') {
    planName = us.planStatus?.planInfo?.planName
      || us.userTier?.name
      || us.planInfo?.planName
      || '';
    accountEmail = String(us.email || '').trim().toLowerCase();
    accountName = String(us.name || '').trim();
    accountTier = String(us.userTier?.name || '').trim();
    const configs = us.cascadeModelConfigData?.clientModelConfigs || [];
    for (const c of configs) {
      const label = c.label || c.displayName || '';
      const mid = c.modelId || c.modelOrAlias?.model || '';
      pushItem(extractQuotaItem(c.quotaInfo, label, mid, nowSec, 'model', 1), true);
      pushItem(extractQuotaItem(c.weeklyQuotaInfo, label, mid, nowSec, 'weekly', 2), false);
    }
    walkQuotaTree(us, 'userStatus', nowSec, (it) => pushItem(it, false));
  }

  const availModels = availResp?.response?.models || availResp?.models || {};
  for (const [id, m] of Object.entries(availModels)) {
    const label = m?.displayName || id;
    pushItem(extractQuotaItem(m?.quotaInfo, label, id, nowSec, 'model', 1), true);
    pushItem(extractQuotaItem(m?.weeklyQuotaInfo, label, id, nowSec, 'weekly', 2), false);
  }
  if (availResp && typeof availResp === 'object') {
    walkQuotaTree(availResp, 'avail', nowSec, (it) => pushItem(it, false));
  }
  if (quotaSummaryResp && typeof quotaSummaryResp === 'object') {
    walkQuotaTree(quotaSummaryResp, 'quotaSummary', nowSec, (it) => pushItem({ ...it, priority: Math.max(it.priority ?? 1, 3) }, false));
  }

  const groupSignals = buildGroupLiveSignals(modelItems);

  // Pick account-level weekly signal (only priority >= 2 and never a per-model 7d entry)
  const pickAccountWeekly = () => {
    const cands = items.filter((x) => {
      if (x.window !== '1w') return false;
      if (!x.next_reset_ts && x.used_pct == null) return false;
      if ((x.priority ?? 1) <= 1) return false;
      if (/argon|neon|hydrogen|carbon|flash|claude|oss/i.test(`${x.label || ''} ${x.model_id || ''}`)) return false;
      return true;
    });
    if (!cands.length) return null;
    cands.sort((a, b) => ((b.priority ?? 1) - (a.priority ?? 1)) || ((b.used_pct ?? -1) - (a.used_pct ?? -1)));
    return cands[0];
  };

  const detectedWeekly = pickAccountWeekly();
  const result = {
    available: items.length > 0,
    plan: planName,
    account: {
      email: accountEmail,
      name: accountName,
      plan: planName,
      tier: accountTier,
    },
    group_signals: groupSignals,
    detected_weekly: detectedWeekly,
    models: modelItems.slice(0, 40),
  };
  if (accountEmail && items.length > 0) {
    writeAccountSnapshot(accountEmail, {
      email: accountEmail,
      name: accountName,
      plan: planName,
      tier: accountTier,
      group_signals: groupSignals,
      detected_weekly: detectedWeekly,
      saved_at: nowSec,
    });
  }
  liveQuotaCache = { fetchedAt: Date.now(), data: result };
  return result;
}

const VALID_QUOTA_IDS = ['gemini-5h', 'gemini-1w', 'claude-5h', 'claude-1w'];
const LEGACY_QUOTA_ALIAS = { '5h': 'gemini-5h', '1w': 'gemini-1w' };

function normalizeQuotaWid(raw) {
  const w = LEGACY_QUOTA_ALIAS[raw] || raw;
  return VALID_QUOTA_IDS.includes(w) ? w : 'gemini-5h';
}

function migrateScopeBucket(raw) {
  if (!raw || typeof raw !== 'object') return {};
  const out = { ...raw };
  if (out['5h'] && !out['gemini-5h']) out['gemini-5h'] = out['5h'];
  if (out['1w'] && !out['gemini-1w']) out['gemini-1w'] = out['1w'];
  return out;
}

function readQuotaConfigStore() {
  if (!existsSync(QUOTA_CONFIG_PATH)) return { by_scope: {} };
  try {
    const raw = JSON.parse(readFileSync(QUOTA_CONFIG_PATH, 'utf8'));
    if (!raw || typeof raw !== 'object') return { by_scope: {} };
    if (raw.by_scope && typeof raw.by_scope === 'object') {
      const norm = {};
      for (const [k, v] of Object.entries(raw.by_scope)) {
        norm[k] = migrateScopeBucket(v);
      }
      return { by_scope: norm };
    }
    return { by_scope: { combined: migrateScopeBucket(raw) } };
  } catch {
    return { by_scope: {} };
  }
}

function readQuotaConfig(scopeKey = 'combined') {
  const store = readQuotaConfigStore();
  return store.by_scope[scopeKey] || {};
}

async function getQuota(forceLive = false, accountMode = 'combined', requestedAccount = '') {
  const { live, ledger } = await syncAccountLedger(forceLive);
  const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
  const { mode, target, active } = resolveAccountScope(accountMode, requestedAccount, defaultActive);
  const scopeKey = mode === 'account' ? target : 'combined';
  const cfg = readQuotaConfig(scopeKey);
  const nowSec = Math.floor(Date.now() / 1000);

  let signalPlan = live.plan;
  let signalAvailable = live.available;
  let signalSource = 'live';
  let snapshotSavedAt = null;
  let gs = live.group_signals || {
    gemini: { families: [], live5h: null },
    claude: { families: [], live5h: null },
  };
  let detectedWeekly = live.detected_weekly || null;

  const allSnapshots = readSnapshots();
  const loggedInEmail = live.account?.email || '';
  const snapForTarget = allSnapshots[mode === 'account' ? target : loggedInEmail] || null;
  const earlyResets = snapForTarget?.early_resets || {};
  const baselines = snapForTarget?.baselines || {};

  const isActiveView = mode === 'combined' || (!loggedInEmail && target !== '__unassigned__') || (loggedInEmail && target === loggedInEmail);
  if (!isActiveView) {
    const snap = target === '__unassigned__' ? null : (allSnapshots[target] || null);
    signalSource = target === '__unassigned__' ? 'rolling' : 'snapshot';
    if (snap) {
      signalPlan = snap.plan || '';
      snapshotSavedAt = snap.saved_at || null;
      signalAvailable = true;
      const stripExpired = (item) => {
        if (!item) return null;
        if (item.next_reset_ts && item.next_reset_ts <= nowSec) {
          return { ...item, used_pct: null, remaining_pct: null };
        }
        return item;
      };
      gs = {
        gemini: {
          families: snap.group_signals?.gemini?.families || [],
          live5h: stripExpired(snap.group_signals?.gemini?.live5h || null),
        },
        claude: {
          families: snap.group_signals?.claude?.families || [],
          live5h: stripExpired(snap.group_signals?.claude?.live5h || null),
        },
      };
      detectedWeekly = stripExpired(snap.detected_weekly || null);
    } else {
      signalPlan = '';
      signalAvailable = false;
      gs = { gemini: { families: [], live5h: null }, claude: { families: [], live5h: null } };
      detectedWeekly = null;
    }
  }

  const buildSpec = (id, durationSec, det, filter) => {
    const man = cfg[id];
    const minStart = earlyResets[id] || null;
    const base = baselines[id] || null;
    const baseFields = base ? { baseline_ts: base.ts, baseline_pct: base.pct } : {};
    if (man && man.enabled) {
      return {
        id,
        duration_sec: durationSec,
        next_reset_ts: man.next_reset_ts || (det ? det.next_reset_ts : null),
        used_pct: man.used_pct != null ? Number(man.used_pct) : (det ? det.used_pct : null),
        source: 'manual',
        ...filter,
      };
    }
    if (det) {
      return {
        id,
        duration_sec: durationSec,
        next_reset_ts: det.next_reset_ts,
        min_start_ts: minStart,
        ...baseFields,
        used_pct: det.used_pct,
        source: signalSource,
        ...filter,
      };
    }
    return { id, duration_sec: durationSec, next_reset_ts: null, min_start_ts: minStart, used_pct: null, source: 'rolling', ...filter };
  };

  const geminiFilter = { exclude_prefixes: ['claude', 'gpt-oss'] };
  const claudeFilter = { model_prefixes: ['claude', 'gpt-oss'] };

  const specs = [
    buildSpec('gemini-5h', 18000, gs.gemini?.live5h || null, geminiFilter),
    buildSpec('gemini-1w', 604800, detectedWeekly, geminiFilter),
    buildSpec('claude-5h', 18000, gs.claude?.live5h || null, claudeFilter),
    buildSpec('claude-1w', 604800, null, claudeFilter),
  ];

  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'quota',
    '--conversations-dir', CONVERSATIONS,
    ...extraConvArgs(),
    '--cache-file', USAGE_CACHE_PATH,
    '--ledger-file', LEDGER_PATH,
    '--account-mode', mode,
    '--account-filter', target,
    '--windows-json', JSON.stringify(specs),
  ];
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args, 30000);
  const parsed = JSON.parse(out);
  const wins = parsed.windows || {};

  const groups = [
    {
      id: 'gemini',
      families: gs.gemini?.families || [],
      w5: wins['gemini-5h'] || null,
      w1: wins['gemini-1w'] || null,
    },
    {
      id: 'claude',
      families: gs.claude?.families || [],
      w5: wins['claude-5h'] || null,
      w1: wins['claude-1w'] || null,
    },
  ];

  return {
    now_ts: parsed.now_ts,
    total_databases: parsed.total_databases,
    account_mode: mode,
    account_filter: target,
    active_account: active,
    is_active_account: isActiveView,
    snapshot_saved_at: snapshotSavedAt,
    accounts_summary: ledger,
    windows: {
      '5h': wins['gemini-5h'] || null,
      '1w': wins['gemini-1w'] || null,
    },
    groups,
    plan: signalPlan,
    live_available: signalAvailable,
    config: cfg,
    updatedAt: new Date().toISOString(),
  };
}

async function saveQuotaConfig(body, accountMode = 'combined', requestedAccount = '') {
  const payload = typeof body === 'string' ? JSON.parse(body) : (body || {});
  const { live } = await syncAccountLedger(false);
  const { mode, target } = resolveAccountScope(accountMode, requestedAccount, live.account?.email || '');
  const scopeKey = mode === 'account' ? target : 'combined';

  const store = readQuotaConfigStore();
  if (payload.reset) {
    delete store.by_scope[scopeKey];
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(QUOTA_CONFIG_PATH, JSON.stringify(store, null, 2));
    return getQuota(true, mode, target);
  }
  const current = { ...(store.by_scope[scopeKey] || {}) };
  for (const [rawWid, entry] of Object.entries(payload)) {
    const wid = normalizeQuotaWid(rawWid);
    if (!VALID_QUOTA_IDS.includes(wid)) continue;
    if (!entry || entry.clear) {
      delete current[wid];
      if (wid === 'gemini-5h') delete current['5h'];
      if (wid === 'gemini-1w') delete current['1w'];
    } else {
      const used = entry.used_pct != null && entry.used_pct !== '' ? Math.max(0, Math.min(100, Number(entry.used_pct))) : null;
      const nextTs = parseIsoSec(entry.next_reset_ts);
      current[wid] = {
        enabled: true,
        used_pct: Number.isFinite(used) ? used : null,
        next_reset_ts: nextTs,
        saved_at: Math.floor(Date.now() / 1000),
      };
    }
  }
  store.by_scope[scopeKey] = current;
  mkdirSync(DATA_DIR, { recursive: true });
  writeFileSync(QUOTA_CONFIG_PATH, JSON.stringify(store, null, 2));
  return getQuota(false, mode, target);
}

app.page('/', () => new Response(readFileSync(join(HERE, 'index.html'), 'utf8'), { contentType: 'text/html' }));

app.api('/api/report', async (data) => {
  try {
    return await report(data.conversationId, data.workspace);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/accounts', async (data) => {
  try {
    const { ledger } = await syncAccountLedger(data.force === '1' || data.force === 'true');
    return { ...ledger, updatedAt: new Date().toISOString() };
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/accounts/claim', async (data) => {
  try {
    const summary = await claimUnassignedEvents(data.email || '');
    summary.relay_override = readRelayOverride();
    return { ...summary, updatedAt: new Date().toISOString() };
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/accounts/alias', async (data) => {
  try {
    const summary = await setAccountAlias(data.email || '', data.alias || '');
    summary.relay_override = readRelayOverride();
    return { ...summary, updatedAt: new Date().toISOString() };
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/accounts/relay', async (data) => {
  try {
    const enabled = data.enabled === '1' || data.enabled === 'true';
    writeRelayOverride(enabled);
    lastLedgerSyncAt = 0;
    sessionUsageCache.clear();
    const { ledger } = await syncAccountLedger(false);
    return { ...ledger, updatedAt: new Date().toISOString() };
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/usage/session', async (data) => {
  try {
    return await sessionUsage(data.conversationId, data.accountMode, data.account);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/usage/history', async (data) => {
  try {
    return await historyUsage(data.range, data.start, data.end, data.accountMode, data.account);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/pricing', async () => {
  try {
    return await getPricing();
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/pricing/save', async (data) => {
  try {
    const rules = typeof data.rules === 'string' ? JSON.parse(data.rules) : data.rules;
    return await savePricing({ rules });
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/pricing/reset', async () => {
  try {
    return await savePricing({ reset: true });
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/quota', async (data) => {
  try {
    return await getQuota(data.force === '1' || data.force === 'true', data.accountMode, data.account);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/quota/save', async (data) => {
  try {
    const wid = normalizeQuotaWid(data.wid);
    return await saveQuotaConfig({
      [wid]: {
        used_pct: data.used_pct,
        next_reset_ts: data.next_reset_ts ? Number(data.next_reset_ts) : null,
      },
    }, data.accountMode, data.account);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/quota/clear', async (data) => {
  try {
    const wid = normalizeQuotaWid(data.wid);
    return await saveQuotaConfig({ [wid]: { clear: true } }, data.accountMode, data.account);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.run();
refreshCatalog();
syncAccountLedger(false).catch(() => {});
setInterval(() => { syncAccountLedger(false).catch(() => {}); }, LEDGER_BG_INTERVAL_MS);
