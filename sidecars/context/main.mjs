// Sidecar backend for the Context Usage panel.
//
// Serves the panel and a /api/report endpoint that runs context_report.py (the
// same parser as the /context skill) on the open conversation's database. The
// model's context window and display name come from the app's live model
// catalog (GetAvailableModels), like the agy CLI.

import { execFile } from 'node:child_process';
import { existsSync, mkdirSync, readdirSync, readFileSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import https from 'node:https';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { Response, SidecarApp } from 'sidecar_sdk';
import {
  generateChallenges,
  loadDetectorData,
  scoreOutputsWithDetector,
  selectSessionSamples,
} from './lm_detector.mjs';

const SELF_FILE = fileURLToPath(import.meta.url);
const HERE = dirname(SELF_FILE);
const PLUGIN_ROOT = join(HERE, '..', '..');
const PLUGIN_JSON_PATH = join(PLUGIN_ROOT, 'plugin.json');
const BOOT_MAIN_SRC = (() => { try { return readFileSync(SELF_FILE, 'utf8'); } catch { return ''; } })();
const SCRIPT = join(HERE, 'context_report.py');
const USAGE_SCRIPT = join(HERE, 'usage_stats.py');
const GEMINI_DIR = process.env.ANTIGRAVITY_GEMINI_DIR || join(homedir(), '.gemini');
const CONVERSATIONS = join(GEMINI_DIR, 'antigravity', 'conversations');
const CLI_CONVERSATIONS = join(GEMINI_DIR, 'antigravity-cli', 'conversations');
const DATA_DIR = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || join(HERE, '.data');
const CATALOG_PATH = join(DATA_DIR, 'model-catalog.json');
const PRICING_PATH = join(DATA_DIR, 'pricing.json');
const USAGE_CACHE_PATH = join(DATA_DIR, 'usage-cache.json');
const FP_CACHE_PATH = join(DATA_DIR, 'fp-cache.json');
const QUOTA_CONFIG_PATH = join(DATA_DIR, 'quota-config.json');
const LEDGER_PATH = join(DATA_DIR, 'account-ledger.json');
const SNAPSHOTS_PATH = join(DATA_DIR, 'account-snapshots.json');
const RELAY_CONFIG_PATH = join(DATA_DIR, 'relay-config.json');
const UPDATE_CONFIG_PATH = join(DATA_DIR, 'update-config.json');
const LMD_HISTORY_PATH = join(DATA_DIR, 'lmd-history.json');
const CATALOG_TTL_MS = 10 * 60 * 1000;
const QUOTA_TTL_MS = 30 * 1000;
const LEDGER_SYNC_TTL_MS = 8 * 1000;
const LEDGER_BG_INTERVAL_MS = 15 * 1000;
const UPDATE_CHECK_INTERVAL_MS = 30 * 60 * 1000;
const RAW_REMOTE_PLUGIN_JSON = 'https://raw.githubusercontent.com/qzkinhit/antigravity-desktop-context/main/plugin.json';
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
    const aliases = {};
    const registerAlias = (rawKey, entry) => {
      const k = String(rawKey || '').trim().toLowerCase();
      if (!k) return;
      if (!aliases[k]) aliases[k] = entry;
    };
    for (const [id, m] of Object.entries(models)) {
      const maxTokens = Number(m?.maxTokens) || 0;
      const displayName = m?.displayName || '';
      const modelEnum = String(m?.model || '').trim();
      const vertexId = String(m?.vertexModelId || '').trim();
      if (maxTokens > 0 || displayName) {
        catalog[id] = {
          maxTokens,
          displayName,
          model: modelEnum,
          vertexModelId: vertexId,
        };
      }
      const aliasEntry = { id, displayName };
      registerAlias(id, aliasEntry);
      if (modelEnum) {
        registerAlias(modelEnum, aliasEntry);
        const phMatch = /^MODEL_PLACEHOLDER_M(\d+)$/i.exec(modelEnum);
        if (phMatch) {
          registerAlias(String(1000 + Number(phMatch[1])), aliasEntry);
        }
      }
      if (vertexId) {
        registerAlias(vertexId, aliasEntry);
        registerAlias(vertexId.replace(/@.*$/, ''), aliasEntry);
      }
    }
    if (Object.keys(catalog).length) {
      catalog.__aliases = aliases;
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
    trackWindow('gemini-1w', prev.group_signals?.gemini?.live1w || prev.detected_weekly, snap.group_signals?.gemini?.live1w || snap.detected_weekly);
    trackWindow('claude-5h', prev.group_signals?.claude?.live5h, snap.group_signals?.claude?.live5h);
    trackWindow('claude-1w', prev.group_signals?.claude?.live1w, snap.group_signals?.claude?.live1w);

    all[email] = { ...snap, early_resets: earlyResets, baselines };
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(SNAPSHOTS_PATH, JSON.stringify(all, null, 2));
  } catch { /* ignore */ }
}

function extraConvArgs() {
  return existsSync(CLI_CONVERSATIONS) ? ['--extra-conversations-dir', CLI_CONVERSATIONS] : [];
}

function catalogArgs() {
  return existsSync(CATALOG_PATH) ? ['--model-catalog', CATALOG_PATH] : [];
}

async function syncAccountLedger(force = false) {
  return withLedgerLock(async () => {
    await refreshCatalog();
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
      ...catalogArgs(),
      '--cache-file', USAGE_CACHE_PATH,
      '--ledger-file', LEDGER_PATH,
      '--account-email', stampEmail,
      '--account-name', stampEmail ? (live.account?.name || '') : '',
      '--account-plan', stampEmail ? (live.plan || '') : '',
      '--account-tier', stampEmail ? (live.account?.tier || '') : '',
      '--relay-override', relayOverride ? '1' : '0',
    ];
    const out = await run(cmd, args, 30000);
    const parsed = JSON.parse(out);
    parsed.relay_override = relayOverride;
    parsed.logged_in_account = rawEmail;
    if (relayOverride) {
      parsed.active_account = '__unassigned__';
      parsed.active_family_group = '';
    }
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

async function saveFamilyGroup(groupId, groupName, membersCsv, clear = false) {
  return withLedgerLock(async () => {
    const live = await fetchLiveQuota(false);
    const { cmd, pre } = await findPython();
    const args = [
      ...pre,
      USAGE_SCRIPT,
      '--mode', 'save-family-group',
      '--ledger-file', LEDGER_PATH,
      '--group-id', String(groupId || 'fg_default').trim(),
      '--group-name', String(groupName || '家庭组').trim(),
      '--group-members', String(membersCsv || '').trim(),
      '--clear-group', clear ? '1' : '0',
    ];
    const out = await run(cmd, args, 10000);
    const parsed = JSON.parse(out);
    const relayOverride = readRelayOverride();
    const rawEmail = live.account?.email || '';
    parsed.relay_override = relayOverride;
    parsed.logged_in_account = rawEmail;
    parsed.active_account = relayOverride ? '__unassigned__' : (rawEmail || parsed.active_account || '');
    if (!relayOverride && rawEmail && Array.isArray(parsed.family_groups)) {
      const hit = parsed.family_groups.find((g) => Array.isArray(g.members) && g.members.includes(rawEmail));
      parsed.active_family_group = hit ? hit.id : '';
      parsed.family_groups.forEach((g) => { g.is_active = Boolean(hit && g.id === hit.id); });
    } else if (relayOverride) {
      parsed.active_family_group = '';
    }
    lastLedgerSummary = parsed;
    lastLedgerSyncAt = Date.now();
    sessionUsageCache.clear();
    return lastLedgerSummary;
  });
}

function resolveAccountScope(accountMode, requestedAccount, activeEmail, ledger = null) {
  const mode = accountMode === 'account' ? 'account' : 'combined';
  const req = String(requestedAccount || '').trim().toLowerCase();
  const active = String(activeEmail || '').trim().toLowerCase();
  let defaultScope = active || 'all';
  if (!req && ledger?.active_family_group && active !== '__unassigned__') {
    defaultScope = `family:${ledger.active_family_group}`;
  }
  const target = mode === 'account' ? (req && req !== 'all' ? req : defaultScope) : 'all';
  return { mode, target, active, defaultScope };
}

function accountMatchesScope(recAccount, mode, target, ledger = null) {
  if (mode !== 'account') return true;
  const f = String(target || '').trim().toLowerCase();
  if (!f || f === 'all') return true;
  const norm = String(recAccount || '__unassigned__').trim().toLowerCase() || '__unassigned__';
  if (f.startsWith('family:')) {
    const gid = f.slice(7);
    const fgs = ledger?.family_groups;
    let members = [];
    if (Array.isArray(fgs)) {
      const hit = fgs.find((g) => g && g.id === gid);
      if (hit && Array.isArray(hit.members)) members = hit.members;
    } else if (fgs && typeof fgs === 'object' && Array.isArray(fgs[gid]?.members)) {
      members = fgs[gid].members;
    }
    return members.map((m) => String(m || '').trim().toLowerCase()).includes(norm);
  }
  if (f.includes(',')) {
    return f.split(',').map((s) => s.trim()).filter(Boolean).includes(norm);
  }
  return norm === f;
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
  const { mode, target, active } = resolveAccountScope(accountMode, requestedAccount, defaultActive, ledger);
  const cacheSlot = `${conversationId}|${mode}|${target}`;
  const key = [fileStamp(db), fileStamp(`${db}-wal`), fileStamp(PRICING_PATH), fileStamp(LEDGER_PATH), fileStamp(CATALOG_PATH)].join('|');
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
    ...catalogArgs(),
    '--ledger-file', LEDGER_PATH,
    '--account-mode', mode,
    '--account-filter', target,
  ];
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args);
  const parsedSession = JSON.parse(out);
  let lmdAnalysis = null;
  if (Array.isArray(parsedSession.lmd_samples) && parsedSession.lmd_samples.length > 0) {
    try {
      const selected = selectSessionSamples(parsedSession.lmd_samples);
      if (selected.length > 0) {
        const lastSample = selected[selected.length - 1];
        const claimedFamily = lastSample.claimed_family
          || parsedSession.fingerprint_summary?.primary_requested_family
          || '';
        const claimedLabel = lastSample.claimed_label
          || parsedSession.fingerprint_summary?.primary_requested_label
          || '';
        const scored = await scoreOutputsWithDetector(selected, DATA_DIR, {
          claimedFamily,
          claimedLabel,
          topK: 8,
        });
        const lmdAcc = String(
          lastSample.account
          || (parsedSession.session_accounts?.length === 1 ? parsedSession.session_accounts[0] : '')
          || (mode === 'account' && target && !target.startsWith('family:') && target !== 'all' ? target : active)
          || '__unassigned__',
        ).trim().toLowerCase();
        lmdAnalysis = {
          ...scored,
          id: `session:${conversationId}:${selected.map((s) => s.step_idx).join('-')}`,
          account: lmdAcc,
          tested_at: lastSample.timestamp || Math.floor(Date.now() / 1000),
          source: 'session',
          auto_from_session: true,
          probed_model_label: claimedLabel || claimedFamily || 'Session Model',
          sample_steps: selected.map((s) => s.step_idx),
          latest_sample_ts: lastSample.timestamp || 0,
          total_session_samples: parsedSession.lmd_samples.length,
        };
        saveLmdHistoryRecord(lmdAnalysis);
      }
    } catch (err) {
      lmdAnalysis = {
        error: 'lmd_failed',
        message: err.message || 'lm-detector 评分失败',
        auto_from_session: true,
      };
    }
  }
  const result = {
    ...parsedSession,
    lmd_analysis: lmdAnalysis,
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
  const { mode, target, active } = resolveAccountScope(accountMode, requestedAccount, defaultActive, ledger);
  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'history',
    '--conversations-dir', CONVERSATIONS,
    ...extraConvArgs(),
    ...catalogArgs(),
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

async function fingerprintAccountReport(range = '7d', start = '', end = '', accountMode = 'combined', requestedAccount = '') {
  const validRange = ['today', '7d', '30d', 'all', 'custom'].includes(range) ? range : '7d';
  const { live, ledger } = await syncAccountLedger(false);
  const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
  const { mode, target, active } = resolveAccountScope(accountMode, requestedAccount, defaultActive, ledger);
  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'fingerprint',
    '--conversations-dir', CONVERSATIONS,
    ...extraConvArgs(),
    ...catalogArgs(),
    '--range', validRange,
    '--cache-file', FP_CACHE_PATH,
    '--ledger-file', LEDGER_PATH,
    '--account-mode', mode,
    '--account-filter', target,
  ];
  if (validRange === 'custom') {
    if (ISO_DATE.test(start || '')) args.push('--start', start);
    if (ISO_DATE.test(end || '')) args.push('--end', end);
  }
  if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
  const out = await run(cmd, args, 45000);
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
  if (
    /(?:^|[^a-z])(?:3p|claude|opus|sonnet|haiku|anthropic|gpt|oss|openai)(?:$|[^a-z])/i.test(s)
    || /model_placeholder_m40[0-5]/i.test(s)
  ) {
    return 'claude';
  }
  return 'gemini';
}

function pickBetterQuotaItem(cur, cand) {
  if (!cand) return cur;
  if (!cur) return cand;
  const curPrio = cur.priority ?? 1;
  const candPrio = cand.priority ?? 1;
  if (candPrio !== curPrio) return candPrio > curPrio ? cand : cur;
  const curUsed = (cur.used_pct ?? 0) > 0 ? 1 : 0;
  const candUsed = (cand.used_pct ?? 0) > 0 ? 1 : 0;
  if (candUsed !== curUsed) return candUsed > curUsed ? cand : cur;
  if ((cand.used_pct ?? -1) !== (cur.used_pct ?? -1)) {
    return (cand.used_pct ?? -1) > (cur.used_pct ?? -1) ? cand : cur;
  }
  return (cand.next_reset_ts ?? Infinity) < (cur.next_reset_ts ?? Infinity) ? cand : cur;
}

function parseQuotaSummaryGroups(quotaSummaryResp, nowSec) {
  const rawGroups = quotaSummaryResp?.response?.groups || quotaSummaryResp?.groups;
  if (!Array.isArray(rawGroups) || !rawGroups.length) return null;
  const pools = {
    gemini: { families: new Set(), live5h: null, live1w: null },
    claude: { families: new Set(), live5h: null, live1w: null },
  };
  let anyBucket = false;

  for (const grp of rawGroups) {
    if (!grp || typeof grp !== 'object') continue;
    const gTitle = String(grp.displayName || grp.name || grp.groupId || '');
    const gDesc = String(grp.description || '');
    const defaultPool = quotaGroupForModel(gTitle, `${grp.groupId || ''} ${gDesc}`);

    // Extract family names from "Models within this group: A, B, C"
    const colonIdx = gDesc.indexOf(':');
    const modelsPart = colonIdx >= 0 ? gDesc.slice(colonIdx + 1) : '';
    if (modelsPart) {
      for (const rawFam of modelsPart.split(',')) {
        const fam = stripThinkingTier(rawFam.trim());
        if (fam && !/^orchestrator/i.test(fam)) {
          pools[defaultPool].families.add(fam);
        }
      }
    }

    const buckets = Array.isArray(grp.buckets) ? grp.buckets : [];
    for (const b of buckets) {
      if (!b || typeof b !== 'object') continue;
      const bid = String(b.bucketId || b.id || '');
      const bLabel = String(b.displayName || b.label || gTitle || bid);
      const poolId = bid ? quotaGroupForModel(bLabel, bid) : defaultPool;
      const hint = `${bid} ${b.window || ''} ${b.windowType || ''} ${bLabel}`;
      const item = extractQuotaItem(b, bLabel, bid, nowSec, hint, 4);
      if (!item) continue;
      anyBucket = true;
      if (item.window === '1w') {
        pools[poolId].live1w = pickBetterQuotaItem(pools[poolId].live1w, item);
      } else if (item.window === '5h') {
        pools[poolId].live5h = pickBetterQuotaItem(pools[poolId].live5h, item);
      }
    }
  }

  return anyBucket ? pools : null;
}

function buildGroupLiveSignals(modelItems, summaryPools, fallbackItems, nowSec) {
  const groups = {
    gemini: { families: new Set(summaryPools?.gemini?.families || []), live5h: summaryPools?.gemini?.live5h || null, live1w: summaryPools?.gemini?.live1w || null },
    claude: { families: new Set(summaryPools?.claude?.families || []), live5h: summaryPools?.claude?.live5h || null, live1w: summaryPools?.claude?.live1w || null },
  };
  const modelFallback = {
    gemini: { live5h: null, live1w: null },
    claude: { live5h: null, live1w: null },
  };

  for (const m of modelItems) {
    const gid = quotaGroupForModel(m.label, m.model_id);
    const fam = stripThinkingTier(m.label) || m.label || m.model_id;
    if (fam && !/^orchestrator/i.test(fam)) groups[gid].families.add(fam);
    if (m.window === '5h' && (m.next_reset_ts || m.used_pct != null)) {
      modelFallback[gid].live5h = pickBetterQuotaItem(modelFallback[gid].live5h, m);
    } else if (m.window === '1w' && (m.next_reset_ts || m.used_pct != null)) {
      modelFallback[gid].live1w = pickBetterQuotaItem(modelFallback[gid].live1w, m);
    }
  }

  // Only inspect generic tree-walked account weekly items if authoritative group summary lacked a 1w bucket
  for (const it of (fallbackItems || [])) {
    if (it.window !== '1w' || (it.priority ?? 1) <= 1) continue;
    if (!it.next_reset_ts && it.used_pct == null) continue;
    const gid = quotaGroupForModel(it.label, it.model_id);
    modelFallback[gid].live1w = pickBetterQuotaItem(modelFallback[gid].live1w, it);
  }

  for (const gid of ['gemini', 'claude']) {
    for (const key of ['live5h', 'live1w']) {
      const auth = groups[gid][key];
      const fb = modelFallback[gid][key];
      if (!auth && fb) {
        // Ignore synthetic `now + 5h` rolling preview resetTime when used_pct === 0
        const isSyntheticPreview = fb.used_pct === 0 && fb.next_reset_ts && Math.abs((fb.next_reset_ts - nowSec) - 18000) <= 180;
        groups[gid][key] = isSyntheticPreview ? { ...fb, next_reset_ts: null } : fb;
      } else if (auth && !auth.next_reset_ts && (auth.used_pct ?? 0) > 0 && fb?.next_reset_ts) {
        groups[gid][key] = { ...auth, next_reset_ts: fb.next_reset_ts };
      }
    }
  }

  return {
    gemini: {
      families: [...groups.gemini.families],
      live5h: groups.gemini.live5h,
      live1w: groups.gemini.live1w,
    },
    claude: {
      families: [...groups.claude.families],
      live5h: groups.claude.live5h,
      live1w: groups.claude.live1w,
    },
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
    const k = `${it.label}|${it.model_id || ''}|${it.window || ''}|${it.next_reset_ts || ''}|${it.used_pct ?? ''}`;
    if (!seenKey.has(k)) {
      seenKey.add(k);
      items.push(it);
    }
    if (isModel && it.label && !isInternalTabModel(it.label, it.model_id)) {
      const mk = `${it.model_id || it.label}|${it.window || ''}|${it.next_reset_ts || ''}`;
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
    const rawPlan = String(us.planStatus?.planInfo?.planName || us.planInfo?.planName || '').trim();
    accountEmail = String(us.email || '').trim().toLowerCase();
    accountName = String(us.name || '').trim();
    accountTier = String(us.userTier?.name || '').trim();
    planName = /ultra/i.test(accountTier)
      ? 'Ultra'
      : (/pro/i.test(accountTier) ? 'Pro' : (rawPlan || accountTier));
    const configs = us.cascadeModelConfigData?.clientModelConfigs || [];
    for (const c of configs) {
      const label = c.label || c.displayName || '';
      const mid = c.modelId || c.modelOrAlias?.model || '';
      pushItem(extractQuotaItem(c.quotaInfo, label, mid, nowSec, 'model', 1), true);
      pushItem(extractQuotaItem(c.weeklyQuotaInfo, label, mid, nowSec, 'weekly', 2), true);
    }
    walkQuotaTree(us, 'userStatus', nowSec, (it) => pushItem(it, false));
  }

  const availModels = availResp?.response?.models || availResp?.models || {};
  for (const [id, m] of Object.entries(availModels)) {
    const label = m?.displayName || id;
    pushItem(extractQuotaItem(m?.quotaInfo, label, id, nowSec, 'model', 1), true);
    pushItem(extractQuotaItem(m?.weeklyQuotaInfo, label, id, nowSec, 'weekly', 2), true);
  }
  if (availResp && typeof availResp === 'object') {
    walkQuotaTree(availResp, 'avail', nowSec, (it) => pushItem(it, false));
  }

  const summaryPools = parseQuotaSummaryGroups(quotaSummaryResp, nowSec);
  if (!summaryPools && quotaSummaryResp && typeof quotaSummaryResp === 'object') {
    walkQuotaTree(quotaSummaryResp, 'quotaSummary', nowSec, (it) => pushItem({ ...it, priority: Math.max(it.priority ?? 1, 3) }, false));
  }

  const groupSignals = buildGroupLiveSignals(modelItems, summaryPools, items, nowSec);
  const detectedWeekly = groupSignals.gemini.live1w || null;
  const hasAnySignal = Boolean(
    items.length > 0
    || groupSignals.gemini.live5h
    || groupSignals.gemini.live1w
    || groupSignals.claude.live5h
    || groupSignals.claude.live1w,
  );

  const result = {
    available: hasAnySignal,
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
  if (accountEmail && hasAnySignal) {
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
  if (!existsSync(QUOTA_CONFIG_PATH)) return { by_scope: {}, learned_caps: {} };
  try {
    const raw = JSON.parse(readFileSync(QUOTA_CONFIG_PATH, 'utf8'));
    if (!raw || typeof raw !== 'object') return { by_scope: {}, learned_caps: {} };
    const learned = (raw.learned_caps && typeof raw.learned_caps === 'object') ? raw.learned_caps : {};
    if (raw.by_scope && typeof raw.by_scope === 'object') {
      const norm = {};
      for (const [k, v] of Object.entries(raw.by_scope)) {
        norm[k] = migrateScopeBucket(v);
      }
      return { by_scope: norm, learned_caps: learned };
    }
    return { by_scope: { combined: migrateScopeBucket(raw) }, learned_caps: learned };
  } catch {
    return { by_scope: {}, learned_caps: {} };
  }
}

function readQuotaConfig(scopeKey = 'combined') {
  const store = readQuotaConfigStore();
  return store.by_scope[scopeKey] || {};
}

function unwrapLearnedCap(entry) {
  if (typeof entry === 'number' && Number.isFinite(entry) && entry > 0) {
    return { cap_usd: entry, party_size: null };
  }
  if (entry && typeof entry === 'object' && Number(entry.cap_usd) > 0) {
    return {
      cap_usd: Number(entry.cap_usd),
      party_size: Number(entry.party_size) > 0 ? Number(entry.party_size) : null,
    };
  }
  return { cap_usd: 0, party_size: null };
}

function readLearnedCaps(scopeKey = 'combined') {
  const store = readQuotaConfigStore();
  const lc = store.learned_caps || {};
  const raw = scopeKey === 'combined' ? (lc.combined || {}) : (lc[scopeKey] || {});
  const out = {};
  for (const [k, v] of Object.entries(raw)) {
    const { cap_usd } = unwrapLearnedCap(v);
    if (cap_usd > 0) out[k] = cap_usd;
  }
  return out;
}

function saveLearnedCaps(scopeKey, wins) {
  if (!scopeKey || !wins || scopeKey === 'combined' || scopeKey === '__unassigned__' || scopeKey.startsWith('family:')) return;
  try {
    const store = readQuotaConfigStore();
    if (!store.learned_caps || typeof store.learned_caps !== 'object') store.learned_caps = {};
    const cur = { ...(store.learned_caps[scopeKey] || {}) };
    let dirty = false;
    for (const wid of VALID_QUOTA_IDS) {
      const w = wins[wid];
      const enoughSignal = w?.est_method === 'delta'
        ? ((w.delta_pct || 0) >= 6 && !w.low_confidence)
        : ((w?.used_pct || 0) >= 8);
      if (w && w.est_total_usd > 0 && w.spent_usd > 0 && enoughSignal && w.est_method !== 'learned_cap' && w.est_method !== 'manual_cap') {
        const prev = unwrapLearnedCap(cur[wid]);
        const prevCap = prev.cap_usd;
        const winParty = Number(w.party_size) || 1;
        const partyChanged = prev.party_size != null && prev.party_size !== winParty;
        // Guard against overwriting a healthy baseline during a sudden >1.6x server quota-drain bug,
        // unless party_size itself changed (e.g. user switched 5h from 2-person to 1-person).
        if (prevCap > 0 && !partyChanged && w.est_total_usd < prevCap * 0.62) continue;
        const nextCap = (prevCap > 0 && !partyChanged)
          ? Math.round((prevCap * 0.65 + w.est_total_usd * 0.35) * 10000) / 10000
          : w.est_total_usd;
        if (Math.abs(prevCap - nextCap) >= 0.05 || prev.party_size !== winParty) {
          cur[wid] = { cap_usd: nextCap, party_size: winParty, updated_at: Math.floor(Date.now() / 1000) };
          dirty = true;
        }
      }
    }
    if (dirty) {
      store.learned_caps[scopeKey] = cur;
      mkdirSync(DATA_DIR, { recursive: true });
      writeFileSync(QUOTA_CONFIG_PATH, JSON.stringify(store, null, 2));
    }
  } catch { /* ignore */ }
}

async function resetLearnedCapForPool(poolOrWid, accountMode = 'combined', requestedAccount = '') {
  const { live, ledger } = await syncAccountLedger(false);
  const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
  const { mode, target } = resolveAccountScope(accountMode, requestedAccount, defaultActive, ledger);
  const scopeKey = mode === 'account' ? target : 'combined';
  const store = readQuotaConfigStore();
  if (store.learned_caps && store.learned_caps[scopeKey]) {
    const p = String(poolOrWid || '').toLowerCase();
    const wids = p === 'gemini'
      ? ['gemini-5h', 'gemini-1w']
      : (p === 'claude' ? ['claude-5h', 'claude-1w'] : [normalizeQuotaWid(p)]);
    for (const wid of wids) {
      delete store.learned_caps[scopeKey][wid];
    }
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(QUOTA_CONFIG_PATH, JSON.stringify(store, null, 2));
  }
  return getQuota(false, mode, target);
}

async function getQuota(forceLive = false, accountMode = 'combined', requestedAccount = '') {
  const { live, ledger } = await syncAccountLedger(forceLive);
  const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
  const { mode, target, active } = resolveAccountScope(accountMode, requestedAccount, defaultActive, ledger);
  const scopeKey = mode === 'account' ? target : 'combined';
  const cfg = readQuotaConfig(scopeKey);
  const learnedCaps = readLearnedCaps(scopeKey);
  const fallbackParty = Math.max(1, Math.min(10, Math.round(Number(cfg.party_size) || 1)));
  const partySize5h = Math.max(1, Math.min(10, Math.round(Number(cfg.party_size_5h ?? fallbackParty) || 1)));
  const partySize1w = Math.max(1, Math.min(10, Math.round(Number(cfg.party_size_1w ?? fallbackParty) || 1)));
  const nowSec = Math.floor(Date.now() / 1000);

  let signalPlan = live.plan;
  let signalAvailable = live.available;
  let signalSource = 'live';
  let snapshotSavedAt = null;
  let gs = live.group_signals || {
    gemini: { families: [], live5h: null, live1w: null },
    claude: { families: [], live5h: null, live1w: null },
  };
  let detectedWeekly = gs.gemini?.live1w || live.detected_weekly || null;

  const allSnapshots = readSnapshots();
  const loggedInEmail = ledger?.relay_override ? '' : (live.account?.email || '');
  let targetFamilyMembers = null;
  if (mode === 'account' && target.startsWith('family:')) {
    const gid = target.slice('family:'.length);
    const grp = (ledger?.family_groups || []).find((g) => g.id === gid);
    targetFamilyMembers = grp?.members || [];
  }

  let snapForTarget = null;
  if (targetFamilyMembers) {
    if (loggedInEmail && targetFamilyMembers.includes(loggedInEmail)) {
      snapForTarget = allSnapshots[loggedInEmail] || null;
    } else {
      for (const m of targetFamilyMembers) {
        const cand = allSnapshots[m];
        if (cand && (!snapForTarget || (cand.saved_at || 0) > (snapForTarget.saved_at || 0))) {
          snapForTarget = cand;
        }
      }
    }
  } else {
    snapForTarget = allSnapshots[mode === 'account' ? target : loggedInEmail] || null;
  }
  const earlyResets = snapForTarget?.early_resets || {};
  const baselines = snapForTarget?.baselines || {};

  const isActiveView = mode === 'combined'
    || (!loggedInEmail && target !== '__unassigned__' && !targetFamilyMembers)
    || (loggedInEmail && (target === loggedInEmail || Boolean(targetFamilyMembers && targetFamilyMembers.includes(loggedInEmail))));
  if (!isActiveView) {
    const snap = target === '__unassigned__' ? null : snapForTarget;
    signalSource = target === '__unassigned__' ? 'rolling' : 'snapshot';
    if (snap) {
      signalPlan = /ultra/i.test(String(snap.tier || '')) ? 'Ultra' : (snap.plan || snap.tier || '');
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
          live1w: stripExpired(snap.group_signals?.gemini?.live1w || snap.detected_weekly || null),
        },
        claude: {
          families: snap.group_signals?.claude?.families || [],
          live5h: stripExpired(snap.group_signals?.claude?.live5h || null),
          live1w: stripExpired(snap.group_signals?.claude?.live1w || null),
        },
      };
      detectedWeekly = gs.gemini.live1w;
    } else {
      signalPlan = '';
      signalAvailable = false;
      gs = {
        gemini: { families: [], live5h: null, live1w: null },
        claude: { families: [], live5h: null, live1w: null },
      };
      detectedWeekly = null;
    }
  }

  const buildSpec = (id, durationSec, det, filter) => {
    const man = cfg[id];
    const winParty = String(id).endsWith('1w') ? partySize1w : partySize5h;
    const minStart = earlyResets[id] || null;
    const base = baselines[id] || null;
    const baseFields = base ? { baseline_ts: base.ts, baseline_pct: base.pct } : {};
    const learnedFields = learnedCaps[id] ? { learned_cap_usd: learnedCaps[id] } : {};
    const manualCapFields = (man && man.cap_usd > 0) ? { manual_cap_usd: Number(man.cap_usd) } : {};
    const hasManualSignal = Boolean(man && man.enabled && (man.used_pct != null || man.next_reset_ts != null));
    if (hasManualSignal) {
      return {
        id,
        duration_sec: durationSec,
        party_size: winParty,
        ...learnedFields,
        ...manualCapFields,
        next_reset_ts: man.next_reset_ts || (det ? det.next_reset_ts : null),
        used_pct: man.used_pct != null ? Number(man.used_pct) : (det ? det.used_pct : null),
        source: 'manual',
        ...filter,
      };
    }
    if (det && (det.used_pct != null || det.next_reset_ts != null)) {
      return {
        id,
        duration_sec: durationSec,
        party_size: winParty,
        ...learnedFields,
        ...manualCapFields,
        next_reset_ts: det.next_reset_ts,
        min_start_ts: minStart,
        ...baseFields,
        used_pct: det.used_pct,
        source: signalSource,
        ...filter,
      };
    }
    return {
      id,
      duration_sec: durationSec,
      party_size: winParty,
      ...learnedFields,
      ...manualCapFields,
      next_reset_ts: null,
      min_start_ts: minStart,
      used_pct: null,
      source: 'rolling',
      ...filter,
    };
  };

  const geminiFilter = { pool: 'gemini', exclude_prefixes: ['claude', 'gpt-oss'] };
  const claudeFilter = { pool: 'claude', model_prefixes: ['claude', 'gpt-oss'] };

  const specs = [
    buildSpec('gemini-5h', 18000, gs.gemini?.live5h || null, geminiFilter),
    buildSpec('gemini-1w', 604800, gs.gemini?.live1w || detectedWeekly || null, geminiFilter),
    buildSpec('claude-5h', 18000, gs.claude?.live5h || null, claudeFilter),
    buildSpec('claude-1w', 604800, gs.claude?.live1w || null, claudeFilter),
  ];

  const { cmd, pre } = await findPython();
  const args = [
    ...pre,
    USAGE_SCRIPT,
    '--mode', 'quota',
    '--conversations-dir', CONVERSATIONS,
    ...extraConvArgs(),
    ...catalogArgs(),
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
  saveLearnedCaps(scopeKey, wins);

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
    party_size: partySize1w,
    party_size_5h: partySize5h,
    party_size_1w: partySize1w,
    live_available: signalAvailable,
    config: cfg,
    updatedAt: new Date().toISOString(),
  };
}

async function saveQuotaConfig(body, accountMode = 'combined', requestedAccount = '') {
  const payload = typeof body === 'string' ? JSON.parse(body) : (body || {});
  const { live, ledger } = await syncAccountLedger(false);
  const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
  const { mode, target } = resolveAccountScope(accountMode, requestedAccount, defaultActive, ledger);
  const scopeKey = mode === 'account' ? target : 'combined';

  const store = readQuotaConfigStore();
  if (payload.reset) {
    delete store.by_scope[scopeKey];
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(QUOTA_CONFIG_PATH, JSON.stringify(store, null, 2));
    return getQuota(true, mode, target);
  }
  const current = { ...(store.by_scope[scopeKey] || {}) };
  if (payload.party_size != null) {
    const ps = Math.max(1, Math.min(10, Math.round(Number(payload.party_size) || 1)));
    const pwin = String(payload.party_window || 'all').toLowerCase();
    if (pwin === '5h') {
      current.party_size_5h = ps;
    } else if (pwin === '1w') {
      current.party_size_1w = ps;
    } else {
      current.party_size = ps;
      current.party_size_5h = ps;
      current.party_size_1w = ps;
    }
  }
  for (const [rawWid, entry] of Object.entries(payload)) {
    const wid = normalizeQuotaWid(rawWid);
    if (rawWid !== wid && !['5h', '1w'].includes(rawWid)) continue;
    if (!VALID_QUOTA_IDS.includes(wid)) continue;
    if (!entry || entry.clear) {
      delete current[wid];
      if (wid === 'gemini-5h') delete current['5h'];
      if (wid === 'gemini-1w') delete current['1w'];
    } else {
      const used = entry.used_pct != null && entry.used_pct !== '' ? Math.max(0, Math.min(100, Number(entry.used_pct))) : null;
      const nextTs = parseIsoSec(entry.next_reset_ts);
      const capVal = entry.cap_usd != null && entry.cap_usd !== '' ? Math.max(0, Number(entry.cap_usd)) : null;
      const hasAny = Number.isFinite(used) || nextTs != null || (Number.isFinite(capVal) && capVal > 0);
      if (!hasAny) {
        delete current[wid];
      } else {
        current[wid] = {
          enabled: Number.isFinite(used) || nextTs != null,
          used_pct: Number.isFinite(used) ? used : null,
          next_reset_ts: nextTs,
          cap_usd: (Number.isFinite(capVal) && capVal > 0) ? Number(capVal.toFixed(4)) : null,
          saved_at: Math.floor(Date.now() / 1000),
        };
      }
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

app.api('/api/accounts/family', async (data) => {
  try {
    const summary = await saveFamilyGroup(
      data.id || 'fg_default',
      data.name || '家庭组',
      data.members || '',
      data.clear === '1' || data.clear === 'true',
    );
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

app.api('/api/fingerprint/account', async (data) => {
  try {
    return await fingerprintAccountReport(data.range, data.start, data.end, data.accountMode, data.account);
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
        cap_usd: data.cap_usd,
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

app.api('/api/quota/relearn', async (data) => {
  try {
    return await resetLearnedCapForPool(data.pool || data.wid || 'gemini', data.accountMode, data.account);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/quota/party', async (data) => {
  try {
    return await saveQuotaConfig({
      party_size: Number(data.party_size) || 1,
      party_window: data.window || 'all',
    }, data.accountMode, data.account);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

// --- plugin GitHub auto-updater ----------------------------------------------

let updateLock = Promise.resolve();
let lastUpdateCheckAt = 0;
let cachedUpdateState = null;

function readDiskVersion() {
  try {
    const raw = JSON.parse(readFileSync(PLUGIN_JSON_PATH, 'utf8'));
    return String(raw?.version || '0.0.0');
  } catch {
    return '0.0.0';
  }
}

function readUpdateConfig() {
  if (!existsSync(UPDATE_CONFIG_PATH)) return { auto_update: true, last_updated_version: '', last_updated_at: 0 };
  try {
    const raw = JSON.parse(readFileSync(UPDATE_CONFIG_PATH, 'utf8'));
    return {
      auto_update: raw?.auto_update !== false,
      last_updated_version: String(raw?.last_updated_version || ''),
      last_updated_at: Number(raw?.last_updated_at || 0),
    };
  } catch {
    return { auto_update: true, last_updated_version: '', last_updated_at: 0 };
  }
}

function writeUpdateConfig(patch) {
  const next = { ...readUpdateConfig(), ...patch };
  try {
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(UPDATE_CONFIG_PATH, JSON.stringify(next, null, 2));
  } catch { /* ignore */ }
  return next;
}

function runGit(args, timeout = 12000) {
  return new Promise((resolve, reject) => {
    execFile('git', ['-C', PLUGIN_ROOT, ...args], {
      timeout,
      maxBuffer: 4 * 1024 * 1024,
      env: { ...process.env, GIT_TERMINAL_PROMPT: '0', LC_ALL: 'C' },
      windowsHide: true,
    }, (err, stdout, stderr) => (err ? reject(new Error((stderr || err.message).trim())) : resolve(stdout)));
  });
}

function fetchHttpsJson(url, timeout = 6000) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { timeout }, (res) => {
      if (res.statusCode < 200 || res.statusCode >= 300) {
        res.resume();
        reject(new Error(`HTTP ${res.statusCode}`));
        return;
      }
      let text = '';
      res.on('data', (c) => { text += c; });
      res.on('end', () => {
        try { resolve(JSON.parse(text)); } catch (e) { reject(e); }
      });
    });
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
  });
}

function compareSemver(a, b) {
  const pa = String(a || '').split('.').map((x) => parseInt(x, 10) || 0);
  const pb = String(b || '').split('.').map((x) => parseInt(x, 10) || 0);
  for (let i = 0; i < 3; i += 1) {
    if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) - (pb[i] || 0);
  }
  return 0;
}

function didMainMjsChangeOnDisk() {
  if (!BOOT_MAIN_SRC) return false;
  try {
    return readFileSync(SELF_FILE, 'utf8') !== BOOT_MAIN_SRC;
  } catch {
    return false;
  }
}

function checkAndMaybeUpdate({ forceCheck = false, applyNow = false } = {}) {
  const job = async () => {
    const cfg = readUpdateConfig();
    const isGitRepo = existsSync(join(PLUGIN_ROOT, '.git'));
    const diskVerBefore = readDiskVersion();

    if (!forceCheck && !applyNow && cachedUpdateState && (Date.now() - lastUpdateCheckAt < UPDATE_CHECK_INTERVAL_MS)) {
      return {
        ...cachedUpdateState,
        disk_version: diskVerBefore,
        auto_update: cfg.auto_update,
        needs_restart: didMainMjsChangeOnDisk(),
      };
    }

    lastUpdateCheckAt = Date.now();
    if (!isGitRepo) {
      let remoteVer = diskVerBefore;
      let checkErr = '';
      try {
        const remotePkg = await fetchHttpsJson(RAW_REMOTE_PLUGIN_JSON);
        if (remotePkg?.version) remoteVer = String(remotePkg.version);
      } catch (e) {
        checkErr = e.message || 'offline';
      }
      cachedUpdateState = {
        is_git_repo: false,
        auto_update: cfg.auto_update,
        disk_version: diskVerBefore,
        remote_version: remoteVer,
        behind_commits: 0,
        update_available: compareSemver(remoteVer, diskVerBefore) > 0,
        dirty_worktree: false,
        just_updated: false,
        latest_note: '',
        last_updated_version: cfg.last_updated_version,
        last_updated_at: cfg.last_updated_at,
        needs_restart: didMainMjsChangeOnDisk(),
        checked_at: new Date().toISOString(),
        check_error: checkErr,
      };
      return cachedUpdateState;
    }

    let checkErr = '';
    let behind = 0;
    let remoteVer = diskVerBefore;
    let latestNote = '';
    let dirty = false;
    let justUpdated = false;

    try {
      const statusOut = await runGit(['status', '--porcelain', '--untracked-files=no'], 5000);
      dirty = statusOut.trim().length > 0;
      await runGit(['fetch', '--quiet', 'origin', 'main'], 12000);
      behind = parseInt((await runGit(['rev-list', '--count', 'HEAD..origin/main'], 5000)).trim(), 10) || 0;
      try {
        const rJson = JSON.parse(await runGit(['show', 'origin/main:plugin.json'], 5000));
        if (rJson?.version) remoteVer = String(rJson.version);
      } catch { /* ignore */ }
      try {
        latestNote = (await runGit(['log', '-1', '--format=%s', 'origin/main'], 5000)).trim();
      } catch { /* ignore */ }

      if (behind > 0 && (applyNow || cfg.auto_update) && !dirty) {
        await runGit(['pull', '--ff-only', 'origin', 'main'], 15000);
        cache.clear();
        sessionUsageCache.clear();
        behind = 0;
        justUpdated = true;
        const newVer = readDiskVersion();
        writeUpdateConfig({ last_updated_version: newVer, last_updated_at: Math.floor(Date.now() / 1000) });
      }
    } catch (e) {
      checkErr = e.message || 'git check failed';
    }

    const updatedCfg = readUpdateConfig();
    const diskVerAfter = readDiskVersion();
    cachedUpdateState = {
      is_git_repo: true,
      auto_update: updatedCfg.auto_update,
      disk_version: diskVerAfter,
      remote_version: remoteVer,
      behind_commits: behind,
      update_available: behind > 0,
      dirty_worktree: dirty,
      just_updated: justUpdated,
      latest_note: latestNote,
      last_updated_version: updatedCfg.last_updated_version,
      last_updated_at: updatedCfg.last_updated_at,
      needs_restart: didMainMjsChangeOnDisk(),
      checked_at: new Date().toISOString(),
      check_error: checkErr,
    };
    return cachedUpdateState;
  };

  const next = updateLock.then(job, job);
  updateLock = next.then(() => {}, () => {});
  return next;
}

// --- persistent blind-test history (`lmd-history.json`) ----------------------

const MAX_LMD_HISTORY = 50;

function readLmdHistoryStore() {
  if (!existsSync(LMD_HISTORY_PATH)) return { version: 1, backfilled: false, records: [] };
  try {
    const raw = JSON.parse(readFileSync(LMD_HISTORY_PATH, 'utf8'));
    if (!raw || typeof raw !== 'object') return { version: 1, backfilled: false, records: [] };
    return {
      version: 1,
      backfilled: Boolean(raw.backfilled),
      records: Array.isArray(raw.records) ? raw.records : [],
    };
  } catch {
    return { version: 1, backfilled: false, records: [] };
  }
}

function writeLmdHistoryStore(store) {
  try {
    mkdirSync(DATA_DIR, { recursive: true });
    writeFileSync(LMD_HISTORY_PATH, JSON.stringify({
      version: 1,
      backfilled: Boolean(store.backfilled),
      records: (store.records || []).slice(0, MAX_LMD_HISTORY),
    }, null, 2));
  } catch { /* ignore */ }
}

function saveLmdHistoryRecord(rec) {
  if (!rec || rec.error || !Array.isArray(rec.top_results) || !rec.top_results.length) {
    return readLmdHistoryStore().records;
  }
  const store = readLmdHistoryStore();
  const id = String(rec.id || `lmd-${Math.floor(Date.now() / 1000)}-${Math.random().toString(36).slice(2, 7)}`);
  const testedAt = Number(rec.tested_at) > 0 ? Number(rec.tested_at) : Math.floor(Date.now() / 1000);
  const acc = String(rec.account || '').trim().toLowerCase() || '__unassigned__';
  const normalized = {
    ...rec,
    id,
    account: acc,
    tested_at: testedAt,
  };
  const filtered = store.records.filter((r) => r && r.id !== id);
  filtered.unshift(normalized);
  filtered.sort((a, b) => (Number(b.tested_at) || 0) - (Number(a.tested_at) || 0));
  store.records = filtered.slice(0, MAX_LMD_HISTORY);
  writeLmdHistoryStore(store);
  return store.records;
}

function readRawLedgerEvents() {
  if (!existsSync(LEDGER_PATH)) return {};
  try {
    const raw = JSON.parse(readFileSync(LEDGER_PATH, 'utf8'));
    return (raw && typeof raw.events === 'object' && raw.events) ? raw.events : {};
  } catch {
    return {};
  }
}

function resolveConvAccountFromEvents(convIdOrPrefix, eventsMap) {
  const key = String(convIdOrPrefix || '').trim();
  if (!key || !eventsMap) return '';
  const exactPrefix = `${key}:`;
  for (const [ek, ev] of Object.entries(eventsMap)) {
    if ((ek.startsWith(exactPrefix) || ek.startsWith(key)) && ev) {
      return String(ev).trim().toLowerCase();
    }
  }
  return '';
}

function hydrateLmdRecordAccounts(records, forceWrite = false) {
  if (!Array.isArray(records) || !records.length) return records || [];
  const needsHydrate = records.some((r) => r && !r.account);
  const probePrefixes = new Set();
  for (const r of records) {
    if (r?.id && r.id.startsWith('probe:')) {
      for (const p of r.id.slice(6).split('-')) {
        if (p.length >= 8) probePrefixes.add(p.slice(0, 8));
      }
    }
  }
  const hasDupSession = records.some(
    (r) => r?.id && r.id.startsWith('session:') && !r.telemetry && probePrefixes.has(r.id.split(':')[1]?.slice(0, 8)),
  );
  if (!needsHydrate && !hasDupSession && !forceWrite) return records;

  const eventsMap = readRawLedgerEvents();
  let changed = false;
  const next = [];
  for (const r of records) {
    if (!r) continue;
    // Remove legacy partial session:<uuid> duplicate if a full probe:<8char> record with telemetry already covers it
    if (r.id && r.id.startsWith('session:') && !r.telemetry) {
      const pref = (r.id.split(':')[1] || '').slice(0, 8);
      if (pref && probePrefixes.has(pref)) {
        changed = true;
        continue;
      }
    }
    if (!r.account) {
      let resolved = '';
      if (r.id?.startsWith('probe:')) {
        const pref = r.id.slice(6).split('-')[0];
        resolved = resolveConvAccountFromEvents(pref, eventsMap);
      } else if (r.id?.startsWith('session:')) {
        const cid = r.id.split(':')[1] || '';
        resolved = resolveConvAccountFromEvents(cid, eventsMap);
      }
      next.push({ ...r, account: resolved || '__unassigned__' });
      changed = true;
    } else {
      next.push(r);
    }
  }
  if (changed) {
    const cur = readLmdHistoryStore();
    writeLmdHistoryStore({ ...cur, records: next });
  }
  return next;
}

function countRecordsByAccount(records) {
  const counts = {};
  for (const r of records || []) {
    if (!r) continue;
    const acc = String(r.account || '__unassigned__').trim().toLowerCase() || '__unassigned__';
    counts[acc] = (counts[acc] || 0) + 1;
  }
  return counts;
}

function deleteLmdHistoryRecord(idOrAll) {
  const store = readLmdHistoryStore();
  if (idOrAll === 'all') {
    store.records = [];
  } else {
    store.records = store.records.filter((r) => r && r.id !== idOrAll);
  }
  writeLmdHistoryStore(store);
  return store.records;
}

let backfillPromise = null;

async function ensureLmdHistoryBackfilled(forceScan = false) {
  const store = readLmdHistoryStore();
  const hydrated = hydrateLmdRecordAccounts(store.records);
  if (!forceScan && store.backfilled) return hydrated;
  if (backfillPromise) return backfillPromise;

  backfillPromise = (async () => {
    try {
      if (!existsSync(CONVERSATIONS)) {
        writeLmdHistoryStore({ ...store, records: hydrated, backfilled: true });
        return hydrated;
      }
      const rawEvents = readRawLedgerEvents();
      const cutoffMs = Date.now() - 14 * 86400 * 1000;
      const candidates = [];
      for (const name of readdirSync(CONVERSATIONS)) {
        if (!name.endsWith('.db')) continue;
        const p = join(CONVERSATIONS, name);
        try {
          const st = statSync(p);
          // Antigravity SQLite `.db` files start around 384–590 KB even for 1-turn probes
          if (st.mtimeMs >= cutoffMs && st.size > 2048 && st.size <= 1_600_000) {
            const birthSec = st.birthtimeMs > 0 ? Math.floor(st.birthtimeMs / 1000) : 0;
            candidates.push({
              id: name.slice(0, -3),
              path: p,
              birthSec,
              mtimeSec: Math.floor(st.mtimeMs / 1000),
            });
          }
        } catch { /* ignore */ }
      }
      candidates.sort((a, b) => (a.birthSec || a.mtimeSec) - (b.birthSec || b.mtimeSec));

      const { cmd, pre } = await findPython();
      const foundTurns = [];
      for (const cand of candidates.slice(-45)) {
        try {
          const args = [...pre, USAGE_SCRIPT, '--mode', 'session', '--db', cand.path, ...catalogArgs(), '--ledger-file', LEDGER_PATH];
          if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
          const parsed = JSON.parse(await run(cmd, args, 12000));
          if (Array.isArray(parsed.lmd_samples) && parsed.lmd_samples.length > 0) {
            const turnAcc = String(
              parsed.recent_calls?.[0]?.account
              || parsed.lmd_samples?.[0]?.account
              || parsed.session_accounts?.[0]
              || resolveConvAccountFromEvents(cand.id, rawEvents)
              || '__unassigned__',
            ).trim().toLowerCase();
            foundTurns.push({
              convId: cand.id,
              account: turnAcc,
              birthSec: cand.birthSec,
              mtimeSec: parsed.updated_at || cand.mtimeSec,
              totalCalls: Number(parsed.summary?.calls || 0),
              samples: parsed.lmd_samples,
              summary: parsed.summary || {},
              fpSum: parsed.fingerprint_summary || {},
              firstCall: parsed.recent_calls?.[0] || null,
            });
          }
        } catch { /* ignore */ }
      }

      if (foundTurns.length > 0) {
        // Group concurrent single-call probe DBs launched together on the same model & account into 3-prompt suites
        const groups = [];
        for (const item of foundTurns) {
          const fam = item.fpSum.primary_requested_family || '';
          const prevGrp = groups[groups.length - 1];
          const sameBurst = (item.birthSec > 0 && prevGrp?.firstBirthSec > 0)
            ? Math.abs(item.birthSec - prevGrp.firstBirthSec) <= 18
            : Math.abs(item.mtimeSec - (prevGrp?.lastTs || 0)) <= 120;
          if (
            prevGrp
            && prevGrp.isSingleProbe
            && item.totalCalls === 1
            && item.samples.length === 1
            && prevGrp.items.length < 3
            && prevGrp.fam === fam
            && prevGrp.account === item.account
            && sameBurst
          ) {
            prevGrp.items.push(item);
            prevGrp.lastTs = Math.max(prevGrp.lastTs, item.mtimeSec);
          } else {
            groups.push({
              isSingleProbe: item.totalCalls === 1 && item.samples.length === 1,
              fam,
              account: item.account,
              firstBirthSec: item.birthSec || 0,
              lastTs: item.mtimeSec,
              items: [item],
            });
          }
        }

        const existingIds = new Set(readLmdHistoryStore().records.map((r) => r.id));
        for (const grp of groups) {
          const allSamples = selectSessionSamples(grp.items.flatMap((x) => x.samples));
          if (!allSamples.length) continue;
          const firstIt = grp.items[0];
          const isAuto = grp.isSingleProbe;
          const recId = isAuto
            ? `probe:${grp.items.map((x) => x.convId.slice(0, 8)).join('-')}`
            : `session:${firstIt.convId}:${allSamples.map((s) => s.step_idx).join('-')}`;
          if (existingIds.has(recId)) continue;

          const claimedFamily = firstIt.fpSum.primary_requested_family || '';
          const claimedLabel = firstIt.firstCall?.display_name || firstIt.fpSum.primary_requested_label || claimedFamily;
          let inTok = 0;
          let outTok = 0;
          let thinkTok = 0;
          let costUsd = 0;
          let sigOk = 0;
          const respModels = new Set();
          const decSpeeds = [];
          for (const it of grp.items) {
            inTok += Number(it.summary.total_input_tokens || 0);
            outTok += Number(it.summary.output_tokens || 0);
            thinkTok += Number(it.summary.thinking_tokens || 0);
            costUsd += Number(it.summary.cost_usd || 0);
            const fp = it.firstCall?.fingerprint;
            if (fp?.response_model) respModels.add(fp.response_model);
            if (fp?.sig_verified) sigOk += 1;
            if (fp?.decode_tok_per_sec > 0) decSpeeds.push(Number(fp.decode_tok_per_sec));
          }
          const scored = await scoreOutputsWithDetector(allSamples, DATA_DIR, {
            claimedFamily,
            claimedLabel,
            topK: 8,
          });
          saveLmdHistoryRecord({
            ...scored,
            id: recId,
            account: grp.account || '__unassigned__',
            tested_at: grp.lastTs,
            source: isAuto ? 'auto_probe' : 'session',
            auto_probed: isAuto,
            auto_from_session: !isAuto,
            probed_model_label: claimedLabel,
            telemetry: {
              calls: grp.items.reduce((a, x) => a + (x.totalCalls || 1), 0),
              input_tokens: inTok,
              output_tokens: outTok,
              thinking_tokens: thinkTok,
              cost_usd: Number(costUsd.toFixed(5)),
              response_models: [...respModels],
              sig_verified_calls: sigOk,
              avg_decode_tok_per_sec: decSpeeds.length
                ? Number((decSpeeds.reduce((a, b) => a + b, 0) / decSpeeds.length).toFixed(1))
                : 0,
            },
          });
          existingIds.add(recId);
        }
      }

      const finalStore = readLmdHistoryStore();
      const cleaned = hydrateLmdRecordAccounts(finalStore.records);
      writeLmdHistoryStore({ ...finalStore, records: cleaned, backfilled: true });
      return cleaned;
    } catch {
      const cur = readLmdHistoryStore();
      const cleaned = hydrateLmdRecordAccounts(cur.records);
      writeLmdHistoryStore({ ...cur, records: cleaned, backfilled: true });
      return cleaned;
    } finally {
      backfillPromise = null;
    }
  })();

  return backfillPromise;
}

// --- one-click auto-send model probe (`ConversationService` + `agy` fallback) --

function convServiceRequest(method, body, timeout = 15000) {
  const addr = (process.env.ANTIGRAVITY_LS_ADDRESS || '').trim();
  const csrf = (process.env.ANTIGRAVITY_CSRF_TOKEN || '').trim();
  if (!addr || !csrf) return Promise.reject(new Error('no language server address'));
  const base = new URL(addr.startsWith('http') ? addr : `http://${addr}`);
  const data = JSON.stringify(body || {});
  const transport = base.protocol === 'https:' ? https : http;
  return new Promise((resolve, reject) => {
    const req = transport.request({
      hostname: base.hostname,
      port: base.port,
      path: `/product.v1.ConversationService/${method}`,
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Connect-Protocol-Version': '1',
        'x-antigravity-csrf-token': csrf,
        'x-codeium-csrf-token': csrf,
        'Content-Length': Buffer.byteLength(data),
      },
      timeout,
      rejectUnauthorized: false,
    }, (res) => {
      let text = '';
      res.on('data', (c) => { text += c; });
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

function estimateProbeCostPerTurn(modelId) {
  const m = String(modelId || '').toLowerCase();
  const isLow = /\blow\b/.test(m);
  const isMed = /\bmedium\b/.test(m);
  const isHigh = /\b(high|xhigh|max)\b/.test(m);
  // Real measured Antigravity ephemeral turn: ~12.5k system prompt input + effort-dependent thinking tokens
  const estIn = 12_500;
  const estOut = isLow ? 1_100 : (isMed ? 3_000 : (isHigh ? 9_200 : 3_000));
  const estSec = isLow ? 12 : (isMed ? 25 : (isHigh ? 75 : 25));
  let inRate = 2.0;
  let outRate = 12.0;
  if (m.includes('carbon') || m.includes('opus')) { inRate = 4.0; outRate = 20.0; }
  else if (m.includes('sonnet')) { inRate = 3.0; outRate = 15.0; }
  else if (m.includes('hydrogen') || m.includes('flash')) { inRate = 0.5; outRate = 3.0; }
  const usd = (estIn * inRate + estOut * outRate) / 1_000_000;
  return {
    is_low: isLow,
    is_medium: isMed,
    is_high: isHigh,
    is_recommended: (/\bhigh\b/.test(m) && !/\bxhigh\b/.test(m)) || isMed,
    est_in_tokens: estIn,
    est_out_tokens: estOut,
    est_sec: estSec,
    est_usd: Number(usd.toFixed(4)),
  };
}

async function listProbeModels() {
  await refreshCatalog();
  const fallback = [
    ['gemini-4-carbon-high', 'Gemini 4 Carbon (High)'],
    ['gemini-4-neon-high', 'Gemini 4 Neon (High)'],
    ['claude-opus-5-5-high', 'Claude Opus 5.5 (High)'],
    ['claude-sonnet-5-5-high', 'Claude Sonnet 5.5 (High)'],
    ['gemini-4-carbon-medium', 'Gemini 4 Carbon (Medium)'],
    ['gemini-4-neon-medium', 'Gemini 4 Neon (Medium)'],
    ['claude-opus-5-5-medium', 'Claude Opus 5.5 (Medium)'],
    ['claude-sonnet-5-5-medium', 'Claude Sonnet 5.5 (Medium)'],
    ['gemini-4-carbon-low', 'Gemini 4 Carbon (Low)'],
    ['gemini-4-neon-low', 'Gemini 4 Neon (Low)'],
    ['claude-opus-5-5-low', 'Claude Opus 5.5 (Low)'],
    ['claude-sonnet-5-5-low', 'Claude Sonnet 5.5 (Low)'],
    ['gemini-4-hydrogen-high', 'Gemini 4 Hydrogen (High)'],
  ];
  let entries = [];
  if (existsSync(CATALOG_PATH)) {
    try {
      const cat = JSON.parse(readFileSync(CATALOG_PATH, 'utf8'));
      for (const [id, info] of Object.entries(cat)) {
        if (id === '__aliases') continue;
        const lowId = id.toLowerCase();
        if (
          lowId.startsWith('tab_')
          || lowId.includes('image')
          || lowId.includes('sonar')
          || lowId.includes('worker')
          || lowId.includes('orchestrator')
          || lowId.includes('tiered')
          || lowId.startsWith('gemini-2.5-flash')
        ) continue;
        const disp = String(info?.displayName || '').trim();
        if (!disp) continue;
        entries.push([id, disp]);
      }
    } catch { /* fallback below */ }
  }
  if (!entries.length) entries = fallback;

  const rankModel = (id) => {
    const s = id.toLowerCase();
    // Rank High & Medium ahead of Low (`High` matches lm-detector default effort; `Medium` balances speed & cost)
    const effortScore = (/\bhigh\b/.test(s) && !/\bxhigh\b/.test(s)) ? 0
      : (/\bmedium\b/.test(s) ? 10 : (/\blow\b/.test(s) ? 20 : 30));
    let famScore = 8;
    if (s.includes('carbon')) famScore = 1;
    else if (s.includes('neon')) famScore = 2;
    else if (s.includes('argon')) famScore = 3;
    else if (s.includes('opus')) famScore = 4;
    else if (s.includes('sonnet')) famScore = 5;
    else if (s.includes('hydrogen')) famScore = 6;
    return effortScore + famScore;
  };
  entries.sort((a, b) => rankModel(a[0]) - rankModel(b[0]) || a[0].localeCompare(b[0]));

  return entries.map(([id, label]) => ({
    id,
    label,
    ...estimateProbeCostPerTurn(id),
  }));
}

const sleepMs = (ms) => new Promise((r) => setTimeout(r, ms));

function resolveAgyBin() {
  const candidates = [
    join(homedir(), '.antigravity', 'bin', 'agy'),
    '/usr/local/bin/agy',
    '/opt/homebrew/bin/agy',
  ];
  for (const p of candidates) {
    if (existsSync(p)) return p;
  }
  return 'agy';
}

async function runSingleProbeTurn(modelId, challenge, staggerMs = 0) {
  if (staggerMs > 0) await sleepMs(staggerMs);

  // 1. Primary path: clean ephemeral conversation via LanguageServer ConversationService (auto-archived)
  let convId = '';
  let lsConnected = false;
  try {
    const created = await convServiceRequest('CreateConversation', {
      title: `[盲测探针] ${modelId}`,
      model: modelId,
      tags: ['desktop-context-probe'],
      prompt: [{ text: challenge.prompt }],
    }, 20000);
    convId = String(created?.conversation?.id || created?.id || '').trim();
    if (convId && UUID.test(convId)) {
      lsConnected = true;
      // High-thinking models (e.g. Carbon High ~9k thinking tokens) can take 60–130s per turn
      const deadline = Date.now() + 185_000;
      while (Date.now() < deadline) {
        await sleepMs(1000);
        try {
          const stateResp = await convServiceRequest('GetConversation', { conversationId: convId }, 8000);
          const runState = String(stateResp?.conversation?.state?.runState || stateResp?.state?.runState || '');
          if (runState === 'RUN_STATE_IDLE' || runState === 'RUN_STATE_CANCELLING') break;
        } catch { /* transient poll hiccup */ }
      }
      await sleepMs(350);
      const dbPath = join(CONVERSATIONS, `${convId}.db`);
      if (existsSync(dbPath)) {
        const { cmd, pre } = await findPython();
        const args = [...pre, USAGE_SCRIPT, '--mode', 'session', '--db', dbPath, ...catalogArgs()];
        if (existsSync(PRICING_PATH)) args.push('--pricing-file', PRICING_PATH);
        const parsed = JSON.parse(await run(cmd, args, 15000));
        const sample = (parsed.lmd_samples || [])[0];
        if (sample && sample.text) {
          return {
            convId,
            text: sample.text,
            expected_count: challenge.expected_count,
            summary: parsed.summary || null,
            call_fp: parsed.recent_calls?.[0]?.fingerprint || null,
          };
        }
      }
      // Do NOT fall through to `agy` CLI if ConversationService already ran a conversation (avoids double-billing & GUI PATH failure)
      throw new Error('上游未返回有效数字序列（可能并发触发瞬时限流）');
    }
  } catch (err) {
    if (lsConnected) throw err;
    // Fall through to agy CLI fallback only when LanguageServer ConversationService is unreachable
  } finally {
    if (convId && UUID.test(convId)) {
      convServiceRequest('UpdateConversation', {
        conversationId: convId,
        annotations: { archived: true },
      }, 6000).catch(() => {});
    }
  }

  // 2. Fallback path: `agy -p` non-interactive single prompt
  const stdout = await run(resolveAgyBin(), [
    '-p', challenge.prompt,
    '--model', modelId,
    '--disable-slash-commands',
  ], 150_000);
  const est = estimateProbeCostPerTurn(modelId);
  return {
    convId: '',
    text: String(stdout || ''),
    expected_count: challenge.expected_count,
    summary: {
      input_tokens: est.est_in_tokens,
      cache_read_tokens: 0,
      output_tokens: est.est_out_tokens,
      thinking_tokens: 0,
      cost_usd: est.est_usd,
      estimated: true,
    },
    call_fp: null,
  };
}

let activeAutoProbeLock = false;
let probeJob = {
  id: '',
  running: false,
  account: '',
  modelId: '',
  modelLabel: '',
  total: 0,
  completed: 0,
  succeeded: 0,
  failed: 0,
  startedAt: 0,
  finishedAt: 0,
  error: '',
  resultId: '',
};

async function executeAutoProbeJob(cleanModel, displayLabel, n, lang, execAccount = '__unassigned__') {
  const jobId = `job:${Date.now()}-${Math.random().toString(36).slice(2, 6)}`;
  const normAcc = String(execAccount || '__unassigned__').trim().toLowerCase() || '__unassigned__';
  activeAutoProbeLock = true;
  probeJob = {
    id: jobId,
    running: true,
    account: normAcc,
    modelId: cleanModel,
    modelLabel: displayLabel,
    total: n,
    completed: 0,
    succeeded: 0,
    failed: 0,
    startedAt: Math.floor(Date.now() / 1000),
    finishedAt: 0,
    error: '',
    resultId: '',
  };

  try {
    const challenges = generateChallenges(n, lang === 'en' ? 'en' : 'zh');
    const [, settled] = await Promise.all([
      loadDetectorData(DATA_DIR),
      Promise.allSettled(
        challenges.map((ch, idx) =>
          // Stagger concurrent turns by 650ms to prevent upstream burst rate-limit (status=8)
          runSingleProbeTurn(cleanModel, ch, idx * 650).then(
            (val) => {
              if (probeJob.id === jobId) {
                probeJob.completed += 1;
                probeJob.succeeded += 1;
              }
              return val;
            },
            (err) => {
              if (probeJob.id === jobId) {
                probeJob.completed += 1;
                probeJob.failed += 1;
              }
              throw err;
            },
          )),
      ),
    ]);

    const turnResults = settled
      .filter((s) => s.status === 'fulfilled' && s.value && s.value.text)
      .map((s) => s.value);

    if (!turnResults.length) {
      const firstErr = settled.find((s) => s.status === 'rejected')?.reason?.message
        || (lang === 'zh' ? '盲测探针未返回有效数字样本，请稍后重试' : 'Probe returned no valid integer samples');
      throw new Error(firstErr);
    }

    let inTok = 0;
    let outTok = 0;
    let thinkTok = 0;
    let costUsd = 0;
    let sigOk = 0;
    const respModels = new Set();
    const decSpeeds = [];

    for (const tr of turnResults) {
      if (tr.summary) {
        inTok += Number(tr.summary.total_input_tokens ?? tr.summary.input_tokens ?? 0);
        outTok += Number(tr.summary.output_tokens || 0);
        thinkTok += Number(tr.summary.thinking_tokens || 0);
        costUsd += Number(tr.summary.cost_usd || 0);
      }
      if (tr.call_fp) {
        if (tr.call_fp.response_model) respModels.add(tr.call_fp.response_model);
        if (tr.call_fp.sig_verified) sigOk += 1;
        if (tr.call_fp.decode_tok_per_sec > 0) decSpeeds.push(Number(tr.call_fp.decode_tok_per_sec));
      }
    }

    const scored = await scoreOutputsWithDetector(turnResults, DATA_DIR, {
      claimedFamily: cleanModel,
      claimedLabel: displayLabel,
      topK: 8,
    });

    syncAccountLedger(false).catch(() => {});

    const nowSec = Math.floor(Date.now() / 1000);
    const convIds = turnResults.map((t) => t.convId).filter(Boolean);
    const recId = convIds.length
      ? `probe:${convIds.map((c) => c.slice(0, 8)).join('-')}`
      : `probe:${nowSec}-${Math.random().toString(36).slice(2, 6)}`;

    const record = {
      ...scored,
      id: recId,
      account: normAcc,
      tested_at: nowSec,
      source: 'auto_probe',
      auto_probed: true,
      probed_model_id: cleanModel,
      probed_model_label: displayLabel,
      telemetry: {
        calls: turnResults.length,
        requested_calls: n,
        failed_calls: n - turnResults.length,
        input_tokens: inTok,
        output_tokens: outTok,
        thinking_tokens: thinkTok,
        cost_usd: Number(costUsd.toFixed(5)),
        response_models: [...respModels],
        sig_verified_calls: sigOk,
        avg_decode_tok_per_sec: decSpeeds.length
          ? Number((decSpeeds.reduce((a, b) => a + b, 0) / decSpeeds.length).toFixed(1))
          : 0,
      },
    };
    const history = saveLmdHistoryRecord(record);
    if (probeJob.id === jobId) {
      probeJob.resultId = recId;
      probeJob.finishedAt = nowSec;
      probeJob.running = false;
    }
    return { ...record, history };
  } catch (err) {
    if (probeJob.id === jobId) {
      probeJob.error = err?.message || 'Auto-probe failed';
      probeJob.finishedAt = Math.floor(Date.now() / 1000);
      probeJob.running = false;
    }
    throw err;
  } finally {
    activeAutoProbeLock = false;
  }
}

async function prepareProbeModel(modelId, count = 1) {
  const cleanModel = String(modelId || '').trim();
  if (!cleanModel || !/^[a-z0-9._-]+$/i.test(cleanModel)) {
    throw new Error('Invalid model ID');
  }
  const n = Math.max(1, Math.min(3, parseInt(count, 10) || 1));
  const models = await listProbeModels();
  const matched = models.find((m) => m.id === cleanModel);
  const displayLabel = matched?.label || cleanModel;
  return { cleanModel, displayLabel, n };
}

async function runAutoProbe(modelId, count = 1, lang = 'zh') {
  if (activeAutoProbeLock) {
    throw new Error(lang === 'zh' ? '已有自动盲测正在后台运行，请稍候…' : 'A probe is already running, please wait…');
  }
  const { cleanModel, displayLabel, n } = await prepareProbeModel(modelId, count);
  const { live, ledger } = await syncAccountLedger(false);
  const execAcc = String(ledger?.active_account || live.account?.email || '__unassigned__').trim().toLowerCase();
  return executeAutoProbeJob(cleanModel, displayLabel, n, lang, execAcc);
}

app.api('/api/lmd/history', async (data) => {
  try {
    const force = data?.force === '1' || data?.force === 'true';
    const [{ live, ledger }, allRecords] = await Promise.all([
      syncAccountLedger(false),
      ensureLmdHistoryBackfilled(force),
    ]);
    const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
    const { mode, target, active } = resolveAccountScope(data?.accountMode, data?.account, defaultActive, ledger);
    const scoped = allRecords.filter((r) => accountMatchesScope(r?.account, mode, target, ledger));
    return {
      records: scoped,
      all_records_count: allRecords.length,
      account_counts: countRecordsByAccount(allRecords),
      account_mode: mode,
      account_filter: target,
      active_account: active,
      job: probeJob,
      updatedAt: new Date().toISOString(),
    };
  } catch (err) {
    return { error: 'failed', message: err.message, records: readLmdHistoryStore().records, job: probeJob };
  }
}, 'GET');

app.api('/api/lmd/history/delete', async (data) => {
  try {
    const id = String(data.id || '').trim();
    const allRecords = id ? deleteLmdHistoryRecord(id) : readLmdHistoryStore().records;
    const { live, ledger } = await syncAccountLedger(false);
    const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
    const { mode, target, active } = resolveAccountScope(data?.accountMode, data?.account, defaultActive, ledger);
    const scoped = allRecords.filter((r) => accountMatchesScope(r?.account, mode, target, ledger));
    return {
      records: scoped,
      all_records_count: allRecords.length,
      account_counts: countRecordsByAccount(allRecords),
      account_mode: mode,
      account_filter: target,
      active_account: active,
      updatedAt: new Date().toISOString(),
    };
  } catch (err) {
    return { error: 'failed', message: err.message, records: [] };
  }
}, 'GET');

app.api('/api/lmd/models', async () => {
  try {
    return { models: await listProbeModels(), updatedAt: new Date().toISOString() };
  } catch (err) {
    return { error: 'failed', message: err.message, models: [] };
  }
}, 'GET');

app.api('/api/lmd/probe/start', async (data) => {
  try {
    if (activeAutoProbeLock || probeJob.running) {
      return { started: false, alreadyRunning: true, job: probeJob };
    }
    const lang = data.lang === 'en' ? 'en' : 'zh';
    const [{ cleanModel, displayLabel, n }, { live, ledger }] = await Promise.all([
      prepareProbeModel(data.model, data.count),
      syncAccountLedger(false),
    ]);
    // Auto-probes execute via the currently active login/relay channel — always attribute to actual executing account
    const execAcc = String(ledger?.active_account || live.account?.email || '__unassigned__').trim().toLowerCase();
    // Launch asynchronously so Antigravity IPC bridge never times out on 60–120s High-thinking probes
    executeAutoProbeJob(cleanModel, displayLabel, n, lang, execAcc).catch(() => {});
    return { started: true, job: probeJob };
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/lmd/probe/status', async (data) => {
  try {
    const store = readLmdHistoryStore();
    const allRecords = hydrateLmdRecordAccounts(store.records);
    const { live, ledger } = await syncAccountLedger(false);
    const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
    const { mode, target, active } = resolveAccountScope(data?.accountMode, data?.account, defaultActive, ledger);
    const scoped = allRecords.filter((r) => accountMatchesScope(r?.account, mode, target, ledger));
    const matched = probeJob.resultId
      ? allRecords.find((r) => r.id === probeJob.resultId) || null
      : null;
    return {
      job: probeJob,
      result: matched,
      records: scoped,
      all_records_count: allRecords.length,
      account_counts: countRecordsByAccount(allRecords),
      account_mode: mode,
      account_filter: target,
      active_account: active,
      updatedAt: new Date().toISOString(),
    };
  } catch (err) {
    return { error: 'failed', message: err.message, job: probeJob, records: [] };
  }
}, 'GET');

app.api('/api/lmd/auto-probe', async (data) => {
  try {
    const count = Math.max(1, Math.min(3, parseInt(data.count, 10) || 1));
    const lang = data.lang === 'en' ? 'en' : 'zh';
    return await runAutoProbe(data.model, count, lang);
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/lmd/challenge', async (data) => {
  try {
    const count = Math.max(1, Math.min(3, parseInt(data.count, 10) || 1));
    const lang = data.lang === 'en' ? 'en' : 'zh';
    const challenges = generateChallenges(count, lang);
    // Warm up the 78-model reference cache asynchronously so scoring is instant once the reply arrives
    loadDetectorData(DATA_DIR).catch(() => {});
    return { challenges, updatedAt: new Date().toISOString() };
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/lmd/score', async (data) => {
  try {
    const rawOutputs = typeof data.outputs === 'string' ? JSON.parse(data.outputs) : data.outputs;
    const claimedFamily = String(data.claimedFamily || '').trim();
    const claimedLabel = String(data.claimedLabel || '').trim();
    const [{ live, ledger }, scored] = await Promise.all([
      syncAccountLedger(false),
      scoreOutputsWithDetector(rawOutputs, DATA_DIR, {
        claimedFamily,
        claimedLabel,
        topK: 10,
      }),
    ]);
    if (scored && !scored.error) {
      const defaultActive = ledger?.active_account || live.account?.email || '__unassigned__';
      const { mode, target, active } = resolveAccountScope(data?.accountMode, data?.account, defaultActive, ledger);
      const explicitAcc = String(data?.targetAccount || '').trim().toLowerCase();
      const recAcc = explicitAcc
        || (mode === 'account' && target && !target.startsWith('family:') && target !== 'all' ? target : active)
        || '__unassigned__';
      const nowSec = Math.floor(Date.now() / 1000);
      const record = {
        ...scored,
        id: `manual:${nowSec}-${Math.random().toString(36).slice(2, 6)}`,
        account: recAcc,
        tested_at: nowSec,
        source: 'manual',
        probed_model_label: claimedLabel || claimedFamily || 'Manual Paste',
      };
      const allHistory = saveLmdHistoryRecord(record);
      const scopedHistory = allHistory.filter((r) => accountMatchesScope(r?.account, mode, target, ledger));
      return {
        ...record,
        history: scopedHistory,
        all_records_count: allHistory.length,
        account_counts: countRecordsByAccount(allHistory),
      };
    }
    return scored;
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.api('/api/update/status', async (data) => {
  try {
    return await checkAndMaybeUpdate({ forceCheck: data.force === '1' || data.force === 'true', applyNow: false });
  } catch (err) {
    return { error: 'failed', message: err.message, disk_version: readDiskVersion() };
  }
}, 'GET');

app.api('/api/update/run', async () => {
  try {
    return await checkAndMaybeUpdate({ forceCheck: true, applyNow: true });
  } catch (err) {
    return { error: 'failed', message: err.message, disk_version: readDiskVersion() };
  }
}, 'GET');

app.api('/api/update/toggle', async (data) => {
  try {
    const enabled = data.enabled === '1' || data.enabled === 'true';
    writeUpdateConfig({ auto_update: enabled });
    if (enabled) {
      return await checkAndMaybeUpdate({ forceCheck: true, applyNow: true });
    }
    return await checkAndMaybeUpdate({ forceCheck: false, applyNow: false });
  } catch (err) {
    return { error: 'failed', message: err.message };
  }
}, 'GET');

app.run();
refreshCatalog();
syncAccountLedger(false).catch(() => {});
setInterval(() => { syncAccountLedger(false).catch(() => {}); }, LEDGER_BG_INTERVAL_MS);
setTimeout(() => { checkAndMaybeUpdate({ forceCheck: true, applyNow: false }).catch(() => {}); }, 6000);
setInterval(() => { checkAndMaybeUpdate({ forceCheck: true, applyNow: false }).catch(() => {}); }, UPDATE_CHECK_INTERVAL_MS);
