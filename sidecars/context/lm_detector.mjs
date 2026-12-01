// Zero-dependency port of Ikaleio/lm-detector (`shared-detector-v2`, MIT License)
// Upstream: https://github.com/Ikaleio/lm-detector
//
// Implements:
//   1. `generateChallenges` (`shared/challenge-browser.js`) — anti-pattern 1..355 integer prompts
//   2. `decodeDetector` (`shared/detector-codec.ts`) — byte-transposed float32 binary decoder
//   3. `loadDetectorData` (`sdk/ts/src/data.ts`) — lazy CDN zstd fetch + local disk & memory cache
//   4. `analyzeSharedOutputs` (`shared/fingerprint-core.js`, `positional.ts`, `shared-detector.ts`)
//      — 751-D Hellinger + Ordered-Blocks + Position-Kernel + Sequence-Transition + SVD Nuisance
//      projection + LDA/kNN/Centroid + Temperature-Calibrated Softmax over 78 reference models.

import { randomBytes, randomUUID } from 'node:crypto';
import { existsSync } from 'node:fs';
import { mkdir, readFile, rename, rm, stat, utimes, writeFile } from 'node:fs/promises';
import https from 'node:https';
import { dirname, join } from 'node:path';
import zlib from 'node:zlib';

export const VALUE_MIN = 1;
export const VALUE_MAX = 355;
export const DIMENSION = VALUE_MAX - VALUE_MIN + 1;
export const ALPHA = 0.5;

const DATA_SCHEMA = 'lmfpd-data-v1';
const DETECTOR_SCHEMA = 'shared-detector-v2';
const DETECTOR_FILE = 'shared_detector.bin';
const CACHE_TTL_SEC = 86_400;

export const DEFAULT_DATA_URLS = [
  'https://cdn.jsdmirror.com/npm/lmfpd-data@latest/',
  'https://lm.ikale.io/data/',
];
const RAW_FALLBACK_BASE = 'https://raw.githubusercontent.com/Ikaleio/lm-detector/HEAD/data/';

const POSITIONAL_WEIGHTS = [0.6, 0.15, 0.125, 0.125];
const CENTRES = Array.from({ length: 24 }, (_, i) => 1 + (i * 354) / 23);
const LAGS = [1, 2, 3, 5, 8, 13, 21, 34];
const SEQUENCE_LIMITS = { autocorrelation: -0.23, small_step_share: 0.05, nearby_pair_share: 0.07 };

// --- 1. Challenge Generator (`shared/challenge-browser.js`) ------------------

function randomIndex(length) {
  const limit = Math.floor(0x100000000 / length) * length;
  let val = 0;
  do {
    val = randomBytes(4).readUInt32LE(0);
  } while (val >= limit);
  return val % length;
}

function choose(values) {
  return values[randomIndex(values.length)];
}

function uniqueLengths(count, usedLengths = []) {
  const available = Array.from({ length: 41 }, (_, index) => 292 + index)
    .filter((len) => !usedLengths.includes(len));
  const output = [];
  const target = Math.min(count, available.length);
  while (output.length < target) {
    output.push(available.splice(randomIndex(available.length), 1)[0]);
  }
  return output;
}

const LANGUAGES = {
  zh: {
    space: '',
    openings: [
      '这是一次独立的数值选择记录。',
      '请完成下面的无语义整数选择任务。',
      '执行一次第一反应取值记录。',
      '生成一组不承载语义的整数选择。',
      '进行一轮快速逐项取值。',
    ],
    actions: [
      '为各个位置分别凭第一反应选择',
      '逐项选择',
      '每次只决定当前一项，共给出',
      '分别凭第一反应给出',
      '逐个直接选择',
    ],
    request: (action, count) => `${action} ${count} 个 1 到 355（含端点）的整数。`,
    rules: '每个位置都要单独选择；不要从 1 开始计数，不要连续递增或递减，也不要采用等差、循环、重复区块或其他规则化模式。'
      + '本任务必须由当前语言模型直接完成：禁止调用或借助任何工具，包括 Python、代码执行器、计算器、搜索、API 和外部随机数生成器；也不要先编写或运行代码。',
    endings: [
      '允许某个数字再次出现；每项写出后不要回头排序、去重或替换。',
      '偶然重复是有效的；不要重新排列或修正已经写出的项目。',
      '相同值可以再次出现；输出过程中不要整理或改写前面的项目。',
      '重复值无需删除；不要筛选、重排或补成某种规律。',
      '不必赋予数字任何含义；已经给出的值保持不变。',
    ],
    separators: [
      '数字之间用逗号或空格分隔均可。',
      '使用一种一致的常见分隔符即可。',
      '可以用逗号、空格或换行分隔。',
      '只要每个整数边界清楚，格式可自行选择。',
    ],
    start: '直接从第一个取值开始输出，不要在序列前重复数量、范围或任务说明。',
  },
  en: {
    space: ' ',
    openings: [
      'This is an independent record of numerical choices.',
      'Complete the following integer-choice task, which carries no semantic meaning.',
      'Record a round of first-instinct choices.',
      'Generate a set of integer choices that carry no meaning.',
      'Make a quick round of item-by-item choices.',
    ],
    actions: [
      'For each position, choose separately by first instinct',
      'Choose, item by item,',
      'Decide only the current item each time, giving a total of',
      'Give, each by first instinct,',
      'Choose directly, one by one,',
    ],
    request: (action, count) => `${action} ${count} integers from 1 to 355, inclusive.`,
    rules: 'Choose separately for every position; do not count up from 1, do not increase or decrease consecutively, and do not use arithmetic progressions, cycles, repeated blocks, or other systematic patterns. '
      + 'The current language model must complete this task directly: do not call or use any tools, including Python, code execution tools, calculators, search, APIs, or external random number generators; do not write or run code beforehand either.',
    endings: [
      'A number may appear again; after writing each item, do not go back to sort, deduplicate, or replace it.',
      'Accidental repetitions are valid; do not rearrange or correct items already written.',
      'The same value may appear again; do not organize or rewrite earlier items while producing the output.',
      'Repeated values do not need to be removed; do not filter, reorder, or fill the sequence into a pattern.',
      'Do not assign meaning to the numbers; keep values already given unchanged.',
    ],
    separators: [
      'Separate the numbers with commas or spaces.',
      'Use one consistent common separator.',
      'You may separate the numbers with commas, spaces, or line breaks.',
      'Choose any format that clearly separates each integer.',
    ],
    start: 'Start the output directly with the first chosen value; do not repeat the count, range, or task instructions before the sequence.',
  },
};

export function generateChallenges(count = 3, lang = 'zh', usedLengths = []) {
  const n = Math.max(1, Math.min(3, Number(count) || 1));
  const template = LANGUAGES[lang === 'en' ? 'en' : 'zh'];
  return uniqueLengths(n, usedLengths).map((length, index) => ({
    id: `probe-${index + 1}-${randomUUID().slice(0, 8)}`,
    expected_count: length,
    prompt: [
      choose(template.openings),
      template.request(choose(template.actions), length),
      template.rules,
      choose(template.endings),
      choose(template.separators),
      template.start,
    ].join(template.space),
  }));
}

// --- 2. Core Features (`fingerprint-core.js` & `positional.ts`) --------------

export function parseNumbers(text) {
  const runs = [];
  let current = [];
  let previousEnd = 0;
  const str = String(text || '');
  for (const match of str.matchAll(/\d+/g)) {
    const separator = str.slice(previousEnd, match.index);
    const value = Number(match[0]);
    if (current.length && /\p{L}/u.test(separator)) {
      runs.push(current);
      current = [];
    }
    if (value >= VALUE_MIN && value <= VALUE_MAX) current.push(value);
    previousEnd = match.index + match[0].length;
  }
  if (current.length) runs.push(current);
  return runs.reduce((best, run) => (run.length > best.length ? run : best), []);
}

export function requestedNumbers(numbers, expectedCount) {
  return expectedCount > 0 ? numbers.slice(0, expectedCount) : numbers;
}

export function countNumbers(numbers) {
  const counts = Array(DIMENSION).fill(0);
  for (let i = 0; i < numbers.length; i += 1) {
    counts[numbers[i] - VALUE_MIN] += 1;
  }
  return counts;
}

const dot = (a, b) => {
  let sum = 0;
  for (let i = 0; i < a.length; i += 1) sum += a[i] * b[i];
  return sum;
};
const mean = (a) => a.reduce((sum, x) => sum + x, 0) / a.length;
const norm = (a) => {
  const n = Math.max(Math.sqrt(dot(a, a)), 1e-12);
  return a.map((x) => x / n);
};
const z = (a) => {
  const m = mean(a);
  const s = Math.max(Math.sqrt(mean(a.map((x) => (x - m) ** 2))), 1e-12);
  return a.map((x) => (x - m) / s);
};
const columnMean = (a) => a[0].map((_, i) => mean(a.map((r) => r[i])));
const median = (a) => {
  const v = [...a].sort((x, y) => x - y);
  const i = Math.floor(v.length / 2);
  return v.length % 2 ? v[i] : (v[i - 1] + v[i]) / 2;
};
const fraction = (length, test) => {
  let hits = 0;
  for (let i = 0; i < length; i += 1) {
    if (test(i)) hits += 1;
  }
  return hits / length;
};

export function hellingerFeature(counts) {
  const total = counts.reduce((sum, value) => sum + value, 0) + ALPHA * DIMENSION;
  return counts.map((value) => Math.sqrt((value + ALPHA) / total));
}

function splitIntoFour(values) {
  const base = Math.floor(values.length / 4);
  const remainder = values.length % 4;
  const chunks = [];
  let start = 0;
  for (let index = 0; index < 4; index += 1) {
    const size = base + (index < remainder ? 1 : 0);
    chunks.push(values.slice(start, start + size));
    start += size;
  }
  return chunks;
}

export function orderedBlockFeature(numbers) {
  const pieces = [];
  for (const chunk of splitIntoFour(numbers)) {
    const bins = Array(16).fill(0.5);
    for (const value of chunk) {
      const index = Math.min(15, Math.floor(((value - 1) / 355) * 16));
      bins[index] += 1;
    }
    const total = bins.reduce((sum, value) => sum + value, 0);
    pieces.push(...bins.map((value) => Math.sqrt(value / total)));
  }
  const lastDigits = Array(10).fill(0.5);
  for (let i = 0; i < numbers.length; i += 1) {
    lastDigits[numbers[i] % 10] += 1;
  }
  const lastTotal = lastDigits.reduce((sum, value) => sum + value, 0);
  pieces.push(...lastDigits.map((value) => Math.sqrt(value / lastTotal)));
  return pieces;
}

function positionKernel(x) {
  const n = x.length;
  const out = Array(34 * 3).fill(0);
  x.forEach((value, position) => {
    const t = ((position + 0.5) * 2) / n - 1;
    const basis = [t, 0.5 * (3 * t * t - 1), 0.5 * (5 * (t ** 3) - 3 * t)];
    const features = [
      ...CENTRES.map((centre) => Math.exp(-0.5 * (((value - centre) / 20) ** 2))),
      ...Array.from({ length: 10 }, (_, digit) => (digit === value % 10 ? 1 : 0)),
    ];
    features.forEach((weight, k) => {
      basis.forEach((b, j) => {
        out[k * 3 + j] += (weight * b) / n;
      });
    });
  });
  return out;
}

function centredTransitions(symbols, bins) {
  const joint = Array(bins * bins).fill(0.5);
  const total = symbols.length - 1 + 0.5 * bins * bins;
  for (let i = 1; i < symbols.length; i += 1) {
    joint[symbols[i - 1] * bins + symbols[i]] += 1;
  }
  for (let i = 0; i < joint.length; i += 1) joint[i] /= total;
  const rows = Array.from(
    { length: bins },
    (_, a) => joint.slice(a * bins, a * bins + bins).reduce((s, v) => s + v, 0),
  );
  const columns = Array.from(
    { length: bins },
    (_, b) => rows.reduce((s, _, a) => s + joint[a * bins + b], 0),
  );
  return joint.map((value, i) => value - rows[Math.floor(i / bins)] * columns[i % bins]);
}

function sequenceFeatures(x) {
  const n = x.length;
  const m = mean(x);
  const sd = Math.max(Math.sqrt(mean(x.map((v) => (v - m) ** 2))), 1);
  const s = x.map((v) => (v - m) / sd);
  const out = [];
  for (const lag of LAGS) {
    const count = n - lag;
    const d = Array.from({ length: count }, (_, i) => x[i + lag] - x[i]);
    out.push(
      mean(d.map((_, i) => s[i + lag] * s[i])),
      mean(d.map(Math.abs)) / 355,
      fraction(count, (i) => d[i] > 0),
      fraction(count, (i) => d[i] === 0),
      fraction(count, (i) => Math.abs(d[i]) <= 5),
      fraction(count, (i) => Math.abs(d[i]) <= 20),
    );
  }
  out.push(...centredTransitions(x.map((v) => Math.min(7, Math.floor(((v - 1) * 8) / 355))), 8));
  out.push(...centredTransitions(x.map((v) => v % 10), 10));
  const difference = Array.from({ length: n - 1 }, (_, i) => x[i + 1] - x[i]);
  const zStep = Array.from({ length: n - 1 }, (_, i) => Math.abs(s[i + 1] - s[i]));
  out.push(
    fraction(n - 2, (i) => Math.sign(difference[i + 1]) === Math.sign(difference[i])),
    fraction(n - 2, (i) => difference[i + 1] === difference[i]),
    fraction(n - 1, (i) => x[i] % 10 === x[i + 1] % 10),
    fraction(n - 1, (i) => zStep[i] > 1),
    fraction(n - 1, (i) => zStep[i] > 2),
  );
  const buckets = x.map((v) => Math.min(15, Math.floor(((v - 1) * 16) / 355)));
  for (const width of [4, 8, 16]) {
    let sum = 0;
    for (let i = 0; i + width <= n; i += 1) {
      sum += new Set(buckets.slice(i, i + width)).size / width;
    }
    out.push(sum / (n - width + 1));
  }
  return out;
}

function positionalFeatures(numbers) {
  return [
    hellingerFeature(countNumbers(numbers)),
    orderedBlockFeature(numbers),
    positionKernel(numbers),
    sequenceFeatures(numbers),
  ];
}

function positionalDecision(numbers, head) {
  const parts = positionalFeatures(numbers);
  const x = parts.flatMap((block, j) => {
    const p = head.params[j];
    const scaled = block.map((v, i) => (v - p.mean[i]) / p.scale[i]);
    const length = Math.max(Math.sqrt(scaled.reduce((sum, v) => sum + v * v, 0)), 1e-12);
    return scaled.map((v) => (v / length) * Math.sqrt(POSITIONAL_WEIGHTS[j]));
  });
  return head.weights.map((row, k) => row.reduce((sum, w, i) => sum + w * x[i], head.bias[k]));
}

// --- 3. Shared Detector Ranker & Calibration (`shared-detector.ts`) ----------

const blocks = (n) => [hellingerFeature(countNumbers(n)), orderedBlockFeature(n)];
const transform = (b, p) => b.flatMap((v, j) => norm(v.map((x, i) => (x - p[j].mean[i]) / p[j].scale[i]))
  .map((x) => x * Math.sqrt(j === 0 ? 0.75 : 0.25)));
const centered = (v, p) => v.map((x, i) => (x - p.feature_mean[i]) / p.feature_scale[i]);
const subtract = (v, b) => {
  const coefficients = b.map((row) => dot(v, row));
  return v.map((x, i) => x - b.reduce((sum, row, j) => sum + coefficients[j] * row[i], 0));
};

const referenceNorms = new WeakMap();
function nearest(x, references) {
  let norms = referenceNorms.get(references);
  if (!norms) {
    norms = references.map((r) => dot(r, r));
    referenceNorms.set(references, norms);
  }
  const xx = dot(x, x);
  return mean(
    references
      .map((r, i) => Math.max(0, xx + norms[i] - 2 * dot(x, r)))
      .sort((a, b) => a - b)
      .slice(0, 7),
  );
}

function baseline(b, bank) {
  const h = bank.hellinger;
  const o = bank.ordered_blocks;
  const hUnit = norm(subtract(centered(b[0], h), h.nuisance_basis));
  const marginal = h.centroids.map((row) => dot(hUnit, row));
  const oCentered = centered(b[1], o);
  const raw = norm(oCentered);
  const projected = norm(subtract(oCentered, o.nuisance_basis));
  const templates = o.centroids.map((_, i) => Math.max(...o.environment_centroids.map((rows) => dot(raw, rows[i]))));
  const nuisance = o.centroids.map((row) => dot(projected, row));
  const tz = z(templates);
  const nz = z(nuisance);
  const ordered = z(tz.map((v, i) => 0.5 * v + 0.5 * nz[i]));
  const mz = z(marginal);
  return mz.map((v, i) => 0.5 * v + 0.5 * ordered[i]);
}

export function supportsSharedDetector(bank, artifact) {
  return Boolean(
    artifact
    && artifact.schema === DETECTOR_SCHEMA
    && bank?.built_at === artifact.bank_built_at
    && Array.isArray(bank?.models)
    && bank.models.length === artifact.model_ids.length
    && bank.models.every((m, i) => m.id === artifact.model_ids[i] && m.response_count === artifact.response_counts[i]),
  );
}

export function calibrateRanking(ranking, artifact) {
  const head = artifact.calibration;
  const binding = head?.binding;
  if (
    !head
    || !binding
    || head.schema !== 'shared-confidence-v2'
    || head.method !== 'ranking-temperature'
    || !Number.isFinite(head.tau)
    || head.tau < 0.001
    || head.tau > 1000
    || binding.base_sha256 !== artifact.base_sha256
    || binding.reference_sha256 !== artifact.source_reference_sha256
    || binding.model_ids.length !== ranking.length
    || ranking.length !== artifact.model_ids.length
    || !ranking.every(Number.isFinite)
    || !binding.model_ids.every((id, i) => id === artifact.model_ids[i])
  ) {
    return null;
  }
  const logits = ranking.map((score) => head.tau * score);
  const maximum = Math.max(...logits);
  const weights = logits.map((value) => Math.exp(value - maximum));
  const sum = weights.reduce((a, b) => a + b, 0);
  return weights.map((value) => value / sum);
}

export function rankSharedNumbers(numbers, artifact) {
  const a = artifact.ranker;
  const full = numbers.map(blocks);
  const ax = full.map((b) => transform(b, a.full_params));
  const lda = numbers.map((n) => {
    const x = transform(blocks(n.slice(0, 128)), a.head_params);
    return z(a.lda_weights.map((row, i) => dot(row, x) + a.lda_bias[i]));
  });
  const l = z(columnMean(lda));
  const near = z(a.references.map((ref) => median(ax.map((x) => -nearest(x, ref)))));
  const base = z(columnMean(full.map((b) => baseline(b, a.bank))));
  const frequency = z(l.map((x, i) => 0.5 * x + 0.25 * near[i] + 0.25 * base[i]));
  const positional = z(columnMean(numbers.map((n) => z(positionalDecision(n, a.positional)))));
  const ranking = frequency.map((x, i) => a.blend.frequency * x + a.blend.positional * positional[i]);
  if (!ranking.every(Number.isFinite)) {
    throw new Error('排名计算产生无效数值，请重试');
  }
  return ranking;
}

function nearbyPairShare(numbers) {
  let close = 0;
  let pairs = 0;
  for (let lag = 1; lag <= 3; lag += 1) {
    for (let i = lag; i < numbers.length; i += 1) {
      if (Math.abs(numbers[i] - numbers[i - lag]) <= 20) close += 1;
      pairs += 1;
    }
  }
  return pairs > 0 ? close / pairs : 1;
}

function sequenceShape(numbers) {
  const shapes = numbers.map((n) => {
    const m = mean(n);
    const variance = mean(n.map((x) => (x - m) ** 2));
    const steps = n.slice(1).map((x, i) => x - n[i]);
    return {
      autocorrelation: variance ? mean(steps.map((_, i) => (n[i + 1] - m) * (n[i] - m))) / variance : 1,
      small_step_share: mean(steps.map((d) => (Math.abs(d) <= 20 ? 1 : 0))),
    };
  });
  const autocorrelation = median(shapes.map((s) => s.autocorrelation));
  const small_step_share = median(shapes.map((s) => s.small_step_share));
  const nearby_pair_share = median(numbers.map(nearbyPairShare));
  return {
    autocorrelation: Number(autocorrelation.toFixed(4)),
    small_step_share: Number(small_step_share.toFixed(4)),
    nearby_pair_share: Number(nearby_pair_share.toFixed(4)),
    model_like:
      autocorrelation <= SEQUENCE_LIMITS.autocorrelation
      || small_step_share <= SEQUENCE_LIMITS.small_step_share
      || nearby_pair_share <= SEQUENCE_LIMITS.nearby_pair_share,
  };
}

export function analyzeSharedOutputs(outputs, bank, artifact, options = { allowPartial: true }) {
  if (!supportsSharedDetector(bank, artifact)) {
    throw new Error('参考指纹库与检测器版本不匹配');
  }
  const parsed = outputs.map((o) => parseNumbers(o.text));
  const diagnostics = outputs.map((o, index) => {
    const exp = Number(o.expected_count) || 0;
    const minimum = Math.max(80, Math.ceil(exp * 0.55));
    const raw = Array.from(String(o.text || '').matchAll(/-?\d+/g), (m) => Number(m[0]));
    return {
      index,
      expected_count: exp || 300,
      parsed_numbers: parsed[index].length,
      minimum_numbers: minimum,
      accepted: parsed[index].length >= minimum,
      raw_out_of_range_count: raw.filter((n) => n < 1 || n > 355).length,
    };
  });
  const used = diagnostics.filter((d) => d.accepted).length;
  const scored = parsed.map((numbers, i) => requestedNumbers(numbers, outputs[i].expected_count));
  const accepted = scored.filter((_, i) => diagnostics[i].accepted);
  const sequence = used ? sequenceShape(accepted) : null;
  const common = {
    probability: null,
    probability_status: 'unavailable',
    used_outputs: used,
    total_models: artifact.model_ids.length,
    diagnostics,
    sequence,
    method: 'shared-detector-v2',
    model_version: { base_sha256: artifact.base_sha256, built_at: artifact.bank_built_at },
  };
  const notModel = {
    ...common,
    prediction: '',
    prediction_name: '不像语言模型回答',
    family_prediction: '',
    family_prediction_name: '',
    results: [],
    decision: 'not_model',
    evidence: {
      insufficient: true,
      label: '不像语言模型回答',
      reason: '相邻数字的跳变形态与参考库语言模型不同（自相关过高或近邻步过多），常见于伪随机数生成器、排序或人工编造。',
      method: 'sequence-shape',
    },
  };

  if (options.allowPartial && used > 0 && used < 3 && outputs.length <= 3) {
    if (!sequence.model_like) return notModel;
    const ranking = rankSharedNumbers(accepted, artifact);
    const order = artifact.model_ids.map((_, i) => i).sort((i, j) => ranking[j] - ranking[i]);
    const results = order.map((i, idx) => ({
      rank: idx + 1,
      model: artifact.model_ids[i],
      display_name: bank.models[i].display_name,
      family: bank.models[i].family,
      family_name: bank.models[i].family_name,
      score: Number(ranking[i].toFixed(4)),
      probability: null,
    }));
    const first = order[0];
    return {
      ...common,
      method: 'shared-ranker-partial-v1',
      decision: 'partial',
      prediction: results[0].model,
      prediction_name: results[0].display_name,
      family_prediction: bank.models[first].family,
      family_prediction_name: bank.models[first].family_name,
      results,
      ranking_score: Number(ranking[first].toFixed(4)),
      calibration: null,
      evidence: {
        insufficient: true,
        label: `部分样本排名（${used}/3）`,
        reason: `已根据 ${used}/3 条有效回答生成 78 模型分布排名；补齐 3 条独立回答即可解锁温度校准 Softmax 置信度。`,
        method: 'partial-sample-ranking',
      },
    };
  }

  if (outputs.length !== 3 || used !== 3) {
    return {
      ...common,
      prediction: '',
      prediction_name: '有效数字不足',
      family_prediction: '',
      family_prediction_name: '',
      results: [],
      decision: 'unscorable',
      evidence: {
        insufficient: true,
        label: '样本不足（至少 80 个 1..355 整数）',
        reason: `当前仅有 ${used}/${outputs.length} 条满足长度下限的回答。请粘贴由语言模型直接生成的 1..355 整数序列。`,
        method: 'complete-three-answers',
      },
    };
  }

  if (!sequence.model_like) return notModel;
  const ranking = rankSharedNumbers(scored, artifact);
  const probabilities = calibrateRanking(ranking, artifact);
  const order = artifact.model_ids.map((_, i) => i).sort((i, j) => ranking[j] - ranking[i]);
  const results = order.map((i, idx) => ({
    rank: idx + 1,
    model: artifact.model_ids[i],
    display_name: bank.models[i].display_name,
    family: bank.models[i].family,
    family_name: bank.models[i].family_name,
    score: Number(ranking[i].toFixed(4)),
    probability: probabilities ? Number(probabilities[i].toFixed(6)) : null,
  }));
  const first = order[0];
  return {
    ...common,
    decision: 'scored',
    prediction: results[0].model,
    prediction_name: results[0].display_name,
    family_prediction: bank.models[first].family,
    family_prediction_name: bank.models[first].family_name,
    results,
    ranking_score: Number(ranking[first].toFixed(4)),
    probability: results[0].probability,
    probability_status: probabilities ? 'reference_calibrated' : 'unavailable',
    probability_scope: probabilities ? 'reference-closed-set' : null,
    calibration: probabilities
      ? {
        method: artifact.calibration.method,
        run: artifact.calibration.calibration_run,
        tau: Number(artifact.calibration.tau.toFixed(4)),
      }
      : null,
    evidence: {
      insufficient: true,
      label: probabilities ? '3/3 库内温度校准排名' : '3/3 未校准排名',
      reason: probabilities
        ? '置信度为 78 模型参考库内的温度 Softmax 闭集相对概率（不含库外未收录模型）。'
        : '候选顺序由 751 维频率+位置综合判别分决定。',
      method: probabilities ? 'reference-calibrated-ranking' : 'uncalibrated-ranking',
    },
  };
}

// --- 4. Binary Codec & Cached Data Loader (`detector-codec.ts` & `data.ts`) --

export function decodeDetector(data) {
  const bytes = data instanceof Uint8Array ? data : new Uint8Array(data);
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const headerLength = view.getUint32(0, true);
  const start = Math.ceil((4 + headerLength) / 4) * 4;
  const count = (bytes.byteLength - start) / 4;
  if (!Number.isInteger(count) || count <= 0) {
    throw new Error('Invalid shared_detector.bin payload');
  }
  const raw = new Uint8Array(count * 4);
  for (let i = 0; i < count; i += 1) {
    for (let b = 0; b < 4; b += 1) {
      raw[i * 4 + b] = bytes[start + b * count + i];
    }
  }
  const little = new DataView(raw.buffer);
  const floats = new Float32Array(count);
  for (let i = 0; i < count; i += 1) {
    floats[i] = little.getFloat32(i * 4, true);
  }
  const headerJson = new TextDecoder().decode(bytes.subarray(4, 4 + headerLength));
  return JSON.parse(headerJson, (_, value) => (
    value && typeof value === 'object' && '$f32' in value
      ? Array.from(floats.subarray(value.$f32, value.$f32 + value.n))
      : value
  ));
}

function downloadHttpsBytes(url, timeoutMs = 20000, maxRedirects = 4) {
  if (typeof globalThis.fetch === 'function') {
    return fetch(url, { signal: AbortSignal.timeout(timeoutMs) }).then(async (res) => {
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      return new Uint8Array(await res.arrayBuffer());
    });
  }
  return new Promise((resolve, reject) => {
    const req = https.get(url, { timeout: timeoutMs }, (res) => {
      if ([301, 302, 307, 308].includes(res.statusCode) && res.headers.location && maxRedirects > 0) {
        res.resume();
        const nextUrl = new URL(res.headers.location, url).toString();
        downloadHttpsBytes(nextUrl, timeoutMs, maxRedirects - 1).then(resolve, reject);
        return;
      }
      if (res.statusCode < 200 || res.statusCode >= 300) {
        res.resume();
        reject(new Error(`HTTP ${res.statusCode}`));
        return;
      }
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve(new Uint8Array(Buffer.concat(chunks))));
    });
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
  });
}

async function readDiskCache(cachePath) {
  try {
    if (!existsSync(cachePath)) return null;
    const [bytes, info] = await Promise.all([readFile(cachePath), stat(cachePath)]);
    const length = bytes.readUInt32LE(0);
    const bundle = JSON.parse(new TextDecoder().decode(bytes.subarray(4, 4 + length)));
    const detector = decodeDetector(bytes.subarray(4 + length));
    if (!supportsSharedDetector(bundle, detector)) return null;
    return {
      data: { bank: bundle, detector },
      version: String(bundle?.files?.[DETECTOR_FILE]?.sha256 || detector.base_sha256 || ''),
      checkedAt: info.mtimeMs,
    };
  } catch {
    return null;
  }
}

async function writeDiskCache(cachePath, bundleBytes, detectorBytes) {
  const length = Buffer.alloc(4);
  length.writeUInt32LE(bundleBytes.byteLength);
  const staging = `${cachePath}.tmp-${randomBytes(6).toString('hex')}`;
  try {
    await mkdir(dirname(cachePath), { recursive: true });
    await writeFile(staging, Buffer.concat([length, Buffer.from(bundleBytes), Buffer.from(detectorBytes)]));
    await rename(staging, cachePath);
  } catch {
    await rm(staging, { force: true }).catch(() => {});
  }
}

async function refreshFromCdn(sources, cachePath, cachedVersion = '') {
  const failures = [];
  const hasZstd = typeof zlib.zstdDecompressSync === 'function';

  if (hasZstd) {
    for (const source of sources) {
      try {
        const bundleBytes = await downloadHttpsBytes(`${source}bundle.json`, 10_000);
        const bundle = JSON.parse(new TextDecoder().decode(bundleBytes));
        if (bundle.schema !== DATA_SCHEMA || bundle.detector_schema !== DETECTOR_SCHEMA) {
          throw new Error(`unsupported schema ${bundle.schema}/${bundle.detector_schema}`);
        }
        const file = bundle.files?.[DETECTOR_FILE];
        if (!file || !Array.isArray(file.parts)) throw new Error('missing detector parts');
        if (cachedVersion && file.sha256 === cachedVersion) {
          const now = new Date();
          await utimes(cachePath, now, now).catch(() => {});
          return null;
        }
        const parts = [];
        for (const part of file.parts) {
          parts.push(Buffer.from(await downloadHttpsBytes(`${source}chunks/${part}`, 45_000)));
        }
        const detectorBytes = new Uint8Array(zlib.zstdDecompressSync(Buffer.concat(parts)));
        const detector = decodeDetector(detectorBytes);
        if (!supportsSharedDetector(bundle, detector)) {
          throw new Error('bank/detector mismatch');
        }
        await writeDiskCache(cachePath, bundleBytes, detectorBytes);
        return { data: { bank: bundle, detector }, version: String(file.sha256 || '') };
      } catch (err) {
        failures.push(`${source}: ${err.message || err}`);
      }
    }
  }

  // Uncompressed fallback for older Node runtimes without `zlib.zstdDecompressSync`
  try {
    const [bankBytes, detectorBytes] = await Promise.all([
      downloadHttpsBytes(`${RAW_FALLBACK_BASE}unified_bank.json`, 25_000),
      downloadHttpsBytes(`${RAW_FALLBACK_BASE}${DETECTOR_FILE}`, 60_000),
    ]);
    const bank = JSON.parse(new TextDecoder().decode(bankBytes));
    const detector = decodeDetector(detectorBytes);
    if (!supportsSharedDetector(bank, detector)) {
      throw new Error('raw bank/detector mismatch');
    }
    const syntheticBundle = Buffer.from(JSON.stringify({
      ...bank,
      schema: DATA_SCHEMA,
      detector_schema: DETECTOR_SCHEMA,
      files: { [DETECTOR_FILE]: { sha256: detector.base_sha256, parts: [] } },
    }));
    await writeDiskCache(cachePath, syntheticBundle, detectorBytes);
    return { data: { bank, detector }, version: String(detector.base_sha256 || '') };
  } catch (err) {
    failures.push(`github-raw: ${err.message || err}`);
  }

  throw new Error(`无法加载 lm-detector 参考指纹库 (${failures.join('; ')})`);
}

let memCache = null; // { cachePath, data, version, checkedAt }
let inflightLoad = null;

export async function loadDetectorData(dataDir, { forceRefresh = false } = {}) {
  const cachePath = join(dataDir, 'lmfpd-cache.bin');
  if (!forceRefresh && memCache && memCache.cachePath === cachePath) {
    if (Date.now() - memCache.checkedAt >= CACHE_TTL_SEC * 1000 && !inflightLoad) {
      refreshFromCdn(DEFAULT_DATA_URLS, cachePath, memCache.version)
        .then((res) => {
          if (res) memCache = { cachePath, data: res.data, version: res.version, checkedAt: Date.now() };
          else if (memCache) memCache.checkedAt = Date.now();
        })
        .catch(() => {});
    }
    return memCache.data;
  }

  if (inflightLoad) return inflightLoad;

  inflightLoad = (async () => {
    try {
      if (!forceRefresh) {
        const disk = await readDiskCache(cachePath);
        if (disk) {
          memCache = { cachePath, data: disk.data, version: disk.version, checkedAt: disk.checkedAt };
          if (Date.now() - disk.checkedAt >= CACHE_TTL_SEC * 1000) {
            refreshFromCdn(DEFAULT_DATA_URLS, cachePath, disk.version)
              .then((res) => {
                if (res) memCache = { cachePath, data: res.data, version: res.version, checkedAt: Date.now() };
              })
              .catch(() => {});
          }
          return disk.data;
        }
      }
      const prevVer = forceRefresh ? '' : (memCache?.version || '');
      const fresh = await refreshFromCdn(DEFAULT_DATA_URLS, cachePath, prevVer);
      if (fresh) {
        memCache = { cachePath, data: fresh.data, version: fresh.version, checkedAt: Date.now() };
        return fresh.data;
      }
      if (memCache) return memCache.data;
      throw new Error('lmfpd cache empty after refresh');
    } finally {
      inflightLoad = null;
    }
  })();

  return inflightLoad;
}

// --- 5. Claimed-Model Comparison & High-Level Scoring ------------------------

function resolveClaimExpectation(claimedFamily = '', claimedLabel = '') {
  const raw = `${claimedFamily} ${claimedLabel}`.trim().toLowerCase();
  if (!raw || raw === 'unknown') return null;

  if (raw.includes('neon')) {
    return {
      vendor: 'gemini',
      label: claimedLabel || 'Gemini Pro (Neon)',
      exactIds: ['gemini-4-neon'],
      downgradeIds: ['gemini-4-hydrogen', 'gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.6-flash', 'gemini-3.5-flash', 'gemini-3.5-flash-lite'],
    };
  }
  if (raw.includes('carbon')) {
    return {
      vendor: 'gemini',
      label: claimedLabel || 'Gemini Pro (Carbon)',
      exactIds: ['gemini-4-carbon'],
      downgradeIds: ['gemini-4-hydrogen', 'gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.6-flash', 'gemini-3.5-flash', 'gemini-3.5-flash-lite'],
    };
  }
  if (raw.includes('argon')) {
    return {
      vendor: 'gemini',
      label: claimedLabel || 'Gemini Pro (Argon)',
      exactIds: ['gemini-4-argon'],
      downgradeIds: ['gemini-4-hydrogen', 'gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.6-flash', 'gemini-3.5-flash', 'gemini-3.5-flash-lite'],
    };
  }
  if (raw.includes('hydrogen') || (raw.includes('gemini') && raw.includes('flash'))) {
    return {
      vendor: 'gemini',
      label: claimedLabel || 'Gemini Flash (Hydrogen)',
      exactIds: ['gemini-4-hydrogen', 'gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.6-flash', 'gemini-3.5-flash', 'gemini-3.5-flash-lite'],
      downgradeIds: ['gemini-3.5-flash-lite'],
    };
  }
  if (raw.includes('gemini') && raw.includes('2.5')) {
    return {
      vendor: 'gemini',
      label: claimedLabel || 'Gemini 2.5 Pro',
      exactIds: ['gemini-2.5-pro'],
      downgradeIds: ['gemini-3.5-flash', 'gemini-3.5-flash-lite'],
    };
  }
  if (raw.includes('gemini')) {
    return {
      vendor: 'gemini',
      label: claimedLabel || 'Gemini Pro',
      exactIds: ['gemini-3.1-pro-preview', 'gemini-4-carbon', 'gemini-4-argon', 'gemini-4-neon', 'gemini-2.5-pro'],
      downgradeIds: ['gemini-4-hydrogen', 'gemini-3.8-flash', 'gemini-3.7-flash', 'gemini-3.6-flash', 'gemini-3.5-flash', 'gemini-3.5-flash-lite'],
    };
  }
  if (raw.includes('opus') || raw.includes('fable')) {
    return {
      vendor: 'claude',
      label: claimedLabel || 'Claude Opus',
      exactIds: ['claude-opus-4.6', 'claude-opus-4.7', 'claude-opus-4.8', 'claude-opus-5', 'claude-opus-5.5', 'claude-fable-5', 'claude-fable-5.1', 'claude-fable-5.2'],
      downgradeIds: ['claude-haiku-4.5', 'claude-haiku-5.5', 'claude-sonnet-4.6', 'claude-sonnet-5', 'claude-sonnet-5.5'],
    };
  }
  if (raw.includes('sonnet')) {
    return {
      vendor: 'claude',
      label: claimedLabel || 'Claude Sonnet',
      exactIds: ['claude-sonnet-4.6', 'claude-sonnet-5', 'claude-sonnet-5.5'],
      downgradeIds: ['claude-haiku-4.5', 'claude-haiku-5.5'],
    };
  }
  if (raw.includes('haiku')) {
    return {
      vendor: 'claude',
      label: claimedLabel || 'Claude Haiku',
      exactIds: ['claude-haiku-4.5', 'claude-haiku-5.5'],
      downgradeIds: [],
    };
  }
  if (raw.includes('claude')) {
    return {
      vendor: 'claude',
      label: claimedLabel || 'Claude',
      exactIds: [],
      downgradeIds: ['claude-haiku-4.5', 'claude-haiku-5.5'],
    };
  }
  if (raw.includes('deepseek')) return { vendor: 'deepseek', label: claimedLabel || 'DeepSeek', exactIds: [], downgradeIds: [] };
  if (raw.includes('qwen')) return { vendor: 'qwen', label: claimedLabel || 'Qwen', exactIds: [], downgradeIds: [] };
  if (raw.includes('glm')) return { vendor: 'glm', label: claimedLabel || 'GLM', exactIds: [], downgradeIds: [] };
  if (raw.includes('kimi')) return { vendor: 'kimi', label: claimedLabel || 'Kimi', exactIds: [], downgradeIds: [] };
  if (raw.includes('gpt')) return { vendor: 'gpt', label: claimedLabel || 'GPT', exactIds: [], downgradeIds: [] };
  if (raw.includes('grok')) return { vendor: 'grok', label: claimedLabel || 'Grok', exactIds: [], downgradeIds: [] };
  return null;
}

export function evaluateClaimMatch(results, claimedFamily = '', claimedLabel = '', usedOutputs = 3) {
  if (!Array.isArray(results) || !results.length) return null;
  const spec = resolveClaimExpectation(claimedFamily, claimedLabel);
  if (!spec) return null;

  const top1 = results[0];
  const exactMatches = spec.exactIds.length
    ? results.filter((r) => spec.exactIds.includes(r.model))
    : results.filter((r) => r.family === spec.vendor);
  const bestExact = exactMatches[0] || null;
  const vendorMatches = results.filter((r) => r.family === spec.vendor);
  const bestVendor = vendorMatches[0] || null;

  let status = 'match';
  let summary = '';

  if (top1.family !== spec.vendor && (!bestVendor || bestVendor.rank >= 4)) {
    const severe = !bestVendor || bestVendor.rank >= 8 || (top1.probability != null && top1.probability >= 0.45);
    status = severe ? 'cross_vendor_sub' : 'warn_mismatch';
    const claimRankTxt = bestExact ? `#${bestExact.rank} (${bestExact.display_name})` : (bestVendor ? `#${bestVendor.rank}` : '未进前列');
    summary = severe
      ? `疑似跨厂商偷换/中转掺水：声称 ${spec.label}，但 78 模型盲测 Top 1 为 ${top1.display_name}（${top1.family_name} 家族），声称模型仅排 ${claimRankTxt}`
      : `家族偏离提醒：Top 1 为 ${top1.display_name}（${top1.family_name}），声称家族最高排 ${claimRankTxt}（建议补齐 3 题复核）`;
  } else if (spec.downgradeIds.includes(top1.model) && (!bestExact || bestExact.rank > top1.rank)) {
    // Single-sample (`usedOutputs < 3`) has natural variance among sibling models when z-score gap is small (<0.6)
    const zGap = bestExact ? (Number(top1.score || 0) - Number(bestExact.score || 0)) : 99;
    if (usedOutputs < 3 && bestExact && bestExact.rank <= 6 && zGap < 0.65) {
      status = 'close_sibling';
      summary = `单题同门近似：Top 1 为 ${top1.display_name}，${bestExact.display_name} 紧随第 #${bestExact.rank}（分差仅 ${zGap.toFixed(2)}，单题波动正常，跑 3 题校准更准）`;
    } else {
      status = 'tier_downgrade';
      const claimRankTxt = bestExact ? `第 #${bestExact.rank}（${bestExact.display_name}）` : '靠后';
      const tag = spec.vendor === 'gemini' ? '疑似同厂降档/掺氢' : '疑似同厂偷降档';
      summary = `${tag}：声称 ${spec.label}，但输出分布最接近轻量模型 ${top1.display_name}（Top 1），目标档位排在 ${claimRankTxt}`;
    }
  } else if (bestExact && bestExact.rank <= 3) {
    status = 'match';
    summary = `盲测指纹吻合：${bestExact.display_name} 位列第 #${bestExact.rank} / ${results.length}（${top1.family_name} 家族一致）`;
  } else {
    status = 'close_sibling';
    const claimRankTxt = bestExact ? `，${bestExact.display_name} 排第 #${bestExact.rank}` : '';
    summary = `同厂高阶近亲：Top 1 为 ${top1.display_name}${claimRankTxt}（同厂商不同快照/代际在单题下常相邻）`;
  }

  return {
    status,
    claimed_label: spec.label,
    claimed_vendor: spec.vendor,
    top1_model: top1.display_name,
    top1_family: top1.family_name,
    best_exact_model: bestExact ? bestExact.display_name : null,
    best_exact_rank: bestExact ? bestExact.rank : null,
    best_exact_probability: bestExact ? bestExact.probability : null,
    best_vendor_rank: bestVendor ? bestVendor.rank : null,
    summary,
  };
}

/**
 * Select the most relevant up-to-3 contiguous samples from a session's `lmd_samples`
 * (avoiding blending samples across different claimed model families or >2h time gaps).
 */
export function selectSessionSamples(rawSamples = []) {
  if (!Array.isArray(rawSamples) || !rawSamples.length) return [];
  const latest = rawSamples[rawSamples.length - 1];
  const selected = [latest];
  for (let i = rawSamples.length - 2; i >= 0 && selected.length < 3; i -= 1) {
    const cur = rawSamples[i];
    const next = selected[0];
    const curFam = String(cur.claimed_family || '');
    const nextFam = String(next.claimed_family || '');
    if (curFam && curFam !== 'unknown' && nextFam && nextFam !== 'unknown' && curFam !== nextFam) {
      break;
    }
    if (cur.timestamp && next.timestamp && Math.abs(next.timestamp - cur.timestamp) > 7200) {
      break;
    }
    selected.unshift(cur);
  }
  return selected;
}

export async function scoreOutputsWithDetector(outputs, dataDir, { claimedFamily = '', claimedLabel = '', topK = 8 } = {}) {
  const cleanOutputs = (Array.isArray(outputs) ? outputs : [])
    .slice(0, 3)
    .map((o) => ({
      text: String(o?.text || ''),
      expected_count: Number(o?.expected_count) > 0 ? Number(o.expected_count) : 300,
    }))
    .filter((o) => o.text.trim().length > 0);

  if (!cleanOutputs.length) {
    return { error: 'empty', message: '请至少提供 1 条包含 1..355 整数序列的模型回复' };
  }

  const { bank, detector } = await loadDetectorData(dataDir);
  const analysis = analyzeSharedOutputs(cleanOutputs, bank, detector, { allowPartial: true });
  const claimMatch = evaluateClaimMatch(analysis.results, claimedFamily, claimedLabel, analysis.used_outputs);

  return {
    decision: analysis.decision,
    method: analysis.method,
    used_outputs: analysis.used_outputs,
    submitted_outputs: cleanOutputs.length,
    total_models: analysis.total_models,
    prediction: analysis.prediction,
    prediction_name: analysis.prediction_name,
    family_prediction: analysis.family_prediction,
    family_prediction_name: analysis.family_prediction_name,
    probability: analysis.probability,
    probability_status: analysis.probability_status,
    calibration: analysis.calibration || null,
    sequence: analysis.sequence,
    diagnostics: analysis.diagnostics,
    evidence: analysis.evidence,
    model_version: analysis.model_version,
    claim_match: claimMatch,
    top_results: (analysis.results || []).slice(0, Math.max(5, topK)),
  };
}
