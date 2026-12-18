// Argo phases collapse to three states worth colouring. Anything still moving
// is "running" rather than a fourth colour nobody can interpret at a glance.
// The names match the design system's --state-ok/warn/danger tokens.
export function state(phase) {
  if (phase === 'Succeeded') return 'ok';
  if (phase === 'Failed' || phase === 'Error') return 'danger';
  return 'warn';
}

export const PRODUCTS = ['snow', 'floe', 'snowfield', 'sundog'];
export const STREAMS = ['latest', 'forky'];
const laneKeyOf = (product, stream = 'latest') => `image-poll-${product}-${stream}`;
// Every product poll lane: all -latest first, then all -forky (ADR-0022).
export const PRODUCT_LANE_KEYS = STREAMS.flatMap((stream) =>
  PRODUCTS.map((product) => laneKeyOf(product, stream)));
// Names come from collected JSON: anything but a string matches no product.
const productKey = (name) => (typeof name === 'string'
  ? PRODUCT_LANE_KEYS.find((key) => name === key || name.startsWith(`${key}-`))
  : undefined);

export function productOf(run) {
  return productKey(run?.laneKey) || productKey(run?.name);
}

// `snow` for the -latest lane, `snow:forky` for the other streams.
export function productDisplayName(laneKey) {
  const [, , product, stream] = String(laneKey ?? '').split('-');
  if (!product) return '';
  return stream && stream !== 'latest' ? `${product}:${stream}` : product;
}

const isProductLane = (lane) => Boolean(productKey(lane.laneKey) || productOf(lane.latest));

// QA evidence that counts as a pass, including an unchanged-digest carry-over.
const qaPassed = (outcome) => outcome === 'passed' || outcome === 'carried';

function pollLane(laneKey, latest, runs) {
  return {
    laneKey, label: 'Registry digest poll', kind: 'poll', template: 'image-poller',
    latest, runs, everGreen: false,
  };
}

export function legacyProductLanes(runs) {
  const byProduct = new Map();
  for (const run of runs) {
    const key = productOf(run);
    if (!key) continue;
    if (byProduct.has(key)) {
      byProduct.get(key).runs++;
    } else {
      byProduct.set(key, pollLane(key, run, 1));
    }
  }
  return [...byProduct.values()];
}

// One pass over the retained lanes indexes the first lane that answers for each
// roster key: a lane's own key and the product key of its latest run both count,
// so one lane can hold two slots and the earliest lane wins either way.
function firstMatchIndex(lanes) {
  const index = new Map();
  for (const lane of lanes) {
    for (const key of [lane.laneKey, productOf(lane.latest)]) {
      if (PRODUCT_LANE_KEYS.includes(key) && !index.has(key)) index.set(key, lane);
    }
  }
  return index;
}

// Supply roster entries even when no workflow has been retained. Old JSON may
// have a single image-poller lane: do not reuse its mixed-product latest run.
export function productLanes(lanes) {
  const existing = lanes.filter((lane) => lane.template !== 'image-poller' || productKey(lane.laneKey));
  const byKey = firstMatchIndex(existing);
  return [...existing.filter((lane) => !isProductLane(lane)),
    ...PRODUCT_LANE_KEYS.map((key) => byKey.get(key) || pollLane(key, null, 0))];
}

// Use the same snapshot composition for the page and the legacy contract test.
export function displayLanes({ lanes = [], runs = [] }) {
  return productLanes([...lanes, ...legacyProductLanes(runs).filter((legacy) =>
    !lanes.some((lane) => lane.laneKey === legacy.laneKey))]);
}

const EVIDENCE_STALE_MS = 6 * 60 * 60 * 1000;

function evidenceAge(lane, generated) {
  const at = Date.parse(lane.latest?.finished || lane.latest?.started);
  const now = Date.parse(generated);
  return Number.isFinite(at) && Number.isFinite(now) && at <= now ? now - at : null;
}

function staleEvidenceAt(age) {
  return age !== null && age > EVIDENCE_STALE_MS;
}

export function staleEvidence(lane, generated) {
  return staleEvidenceAt(evidenceAge(lane, generated));
}

// The page shows a snapshot by the viewer's clock, not only the collector's:
// publication can stop while the lab still looks healthy in the stored data.
export const SNAPSHOT_STALE_MS = 2 * 60 * 60 * 1000;
export const SNAPSHOT_FUTURE_TOLERANCE_MS = 5 * 60 * 1000;

function snapshotAge(generated, nowMs) {
  const then = Date.parse(generated);
  if (!Number.isFinite(then) || !Number.isFinite(nowMs)) return null;
  return nowMs - then;
}

export function snapshotStale(generated, nowMs = Date.now()) {
  const age = snapshotAge(generated, nowMs);
  if (age === null) return true;
  if (age < -SNAPSHOT_FUTURE_TOLERANCE_MS) return true;
  return age > SNAPSHOT_STALE_MS;
}

export function snapshotAgeText(generated, nowMs = Date.now()) {
  const age = snapshotAge(generated, nowMs);
  if (age === null) return 'unknown';
  const minutes = Math.max(0, Math.floor(age / 60000));
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (hours > 0) return rest > 0 ? `${hours} h ${rest} min` : `${hours} h`;
  if (minutes > 0) return `${minutes} min`;
  return 'less than 1 min';
}

// The product decision and the evidence age belong together: a caller that
// already knows the lane is a product lane passes both inputs to the private
// classifier, so the decision runs once per lane and no timestamp is parsed
// for a non-product lane.
function laneEvidence(lane, generated) {
  const product = isProductLane(lane);
  return { product, age: product ? evidenceAge(lane, generated) : null };
}

// A non-product lane that has never succeeded is unproven rather than a
// product finding. Product failures with actual QA evidence retain their red.
function laneStateAt(lane, product, age) {
  if (product) {
    if (!lane.latest) return 'unknown';
    if (age === null) return 'unknown';
    if (lane.latest.qaOutcome === 'failed') return 'danger';
    if (staleEvidenceAt(age)) return 'stale';
    // An unchanged-digest poll carries the last pass for that digest.
    if (qaPassed(lane.latest.qaOutcome)) return 'ok';
    return 'unknown';
  }
  if (lane.everGreen === false && state(lane.latest.phase) === 'danger') return 'unproven';
  return state(lane.latest.phase);
}

export function laneState(lane, generated) {
  const { product, age } = laneEvidence(lane, generated);
  return laneStateAt(lane, product, age);
}

export function laneLabel(lane, generated) {
  const { product, age } = laneEvidence(lane, generated);
  const status = laneStateAt(lane, product, age);
  if (product) {
    if (status === 'ok') {
      return lane.latest.qaOutcome === 'carried' ? 'QA passed (digest unchanged)' : 'QA passed';
    }
    if (status === 'danger') return staleEvidenceAt(age) ? 'QA failed (stale evidence)' : 'QA failed';
    if (!lane.latest) return 'no poll record';
    // The stale state keeps old passes from looking green, but age must not
    // erase whether this poll ever provided verifiable QA evidence.
    if (status === 'stale' && qaPassed(lane.latest.qaOutcome)) return 'stale';
    const qa = !lane.latest.qaOutcome ? 'QA unknown (legacy)'
      : lane.latest.qaOutcome === 'not-run' ? 'QA not run' : 'QA unknown';
    if (status !== 'stale') return qa;
    return qa.endsWith(')') ? `${qa.slice(0, -1)}; stale evidence)` : `${qa} (stale evidence)`;
  }
  return status === 'unproven' ? 'unproven' : lane.latest.phase;
}

// Stale is an overlapping age qualifier, not a mutually exclusive QA outcome:
// a confirmed old failure remains failed while an old pass cannot count as green.
export function productEvidenceCounts(lanes, generated) {
  const counts = { passed: 0, failed: 0, unknown: 0, stale: 0 };
  for (const lane of lanes) {
    if (!isProductLane(lane)) continue;
    const age = evidenceAge(lane, generated);
    const status = laneStateAt(lane, true, age);
    if (status === 'ok') counts.passed++;
    if (status === 'danger') counts.failed++;
    if (status === 'unknown' || (status === 'stale' && !qaPassed(lane.latest.qaOutcome))) counts.unknown++;
    if (staleEvidenceAt(age)) counts.stale++;
  }
  return counts;
}

export function duration(seconds) {
  if (seconds == null) return '—';
  if (seconds < 90) return `${seconds}s`;
  const m = Math.floor(seconds / 60);
  return m < 90 ? `${m}m` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

export function when(ts) {
  if (!ts) return '—';
  return ts.replace('T', ' ').replace('Z', ' UTC');
}

// The topbar pill is a mono kicker, so it drops seconds to stay one short line.
export function stampOf(ts) {
  if (!ts) return null;
  return ts.replace('T', ' ').replace(/:\d\dZ$/, ' UTC');
}
