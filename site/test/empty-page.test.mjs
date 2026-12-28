import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { cpSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

const site = fileURLToPath(new URL('..', import.meta.url));

function buildSnapshot(snapshot) {
  const sandbox = mkdtempSync(join(tmpdir(), 'lab-empty-'));
  try {
    cpSync(join(site, 'src'), join(sandbox, 'src'), { recursive: true });
    cpSync(join(site, 'astro.config.mjs'), join(sandbox, 'astro.config.mjs'));
    cpSync(join(site, 'package.json'), join(sandbox, 'package.json'));
    writeFileSync(join(sandbox, 'src/data/runs.json'), JSON.stringify(snapshot));
    symlinkSync(join(site, 'node_modules'), join(sandbox, 'node_modules'), 'dir');

    execFileSync(process.execPath, [join(site, 'node_modules/astro/bin/astro.mjs'), 'build'], {
      cwd: sandbox, encoding: 'utf8', stdio: 'pipe',
    });
    return readFileSync(join(sandbox, 'dist/index.html'), 'utf8');
  } finally {
    rmSync(sandbox, { recursive: true, force: true });
  }
}

test('empty snapshot builds a roster with zero runs but no recent table', () => {
  const html = buildSnapshot(JSON.parse(readFileSync(join(site, 'test/fixtures/empty-runs.json'), 'utf8')));
  const cards = [...html.matchAll(/<article class="card unknown"[^>]*>[\s\S]*?<\/article>/g)]
    .map(([card]) => card);
  assert.equal(cards.length, 8);
  const names = ['snow', 'floe', 'snowfield', 'sundog'].flatMap((product) => [product, `${product}:forky`]);
  for (const product of names) {
    const card = cards.find((markup) => markup.includes(`${product} · Registry digest poll`));
    assert.ok(card, `${product} roster card missing`);
    assert.match(card, /no poll record/);
    assert.match(card, /0 runs retained/);
  }
  assert.match(html, /<span[^>]*>Lanes<\/span>\s*<strong[^>]*>8<\/strong>/);
  assert.match(html, /<span[^>]*>Runs<\/span>\s*<strong[^>]*>0<\/strong>/);
  assert.match(html, /<span[^>]*>Unknown \/ stale evidence<\/span>\s*<strong[^>]*>8 \/ 0<\/strong>/);
  assert.doesNotMatch(html, /<[^>]+class="empty"/);
  assert.doesNotMatch(html, /No run data yet/);
  assert.doesNotMatch(html, /<section[^>]+class="card table-card"/);
});

test('historical QA uses the first retained actual outcome for each lane', () => {
  const generated = '2026-09-24T23:30:17Z';
  const run = (product, id, qaOutcome) => ({
    name: `image-poll-${product}-latest-${id}`, laneKey: `image-poll-${product}-latest`, phase: 'Succeeded', finished: generated, qaOutcome,
  });
  const html = buildSnapshot({
    generated,
    runs: [
      run('snow', 4, 'carried'),
      run('snow', 3, 'unknown'),
      run('snow', 2, 'failed'),
      run('snow', 1, 'passed'),
      run('floe', 1, 'passed'),
    ],
  });
  const cards = [...html.matchAll(/<article class="card [^"]+"[^>]*>[\s\S]*?<\/article>/g)]
    .map(([card]) => card);
  for (const [product, expected] of [
    ['snow', 'failed'], ['floe', 'passed'], ['snowfield', 'not verified in this snapshot'],
  ]) {
    const card = cards.find((markup) => markup.includes(`${product} · Registry digest poll`));
    assert.ok(card, `${product} roster card missing`);
    assert.ok(card.includes(`Last actual QA in retained runs: ${expected}`), `${product}: expected ${expected}`);
  }
});

test('recent runs do not fill missing rollups or infer a pass from result text', () => {
  const generated = '2026-09-24T23:30:17Z';
  const run = {
    name: 'image-poll-snow-latest-1', laneKey: 'image-poll-snow-latest',
    phase: 'Succeeded', started: generated, qaOutcome: 'unknown', result: '14 passed',
  };
  const html = buildSnapshot({ generated, lanes: [], runs: [run] });
  const snow = [...html.matchAll(/<article class="card [^"]+"[^>]*>[\s\S]*?<\/article>/g)]
    .find(([card]) => card.includes('snow · Registry digest poll'))?.[0];
  assert.ok(snow);
  assert.match(snow, /no poll record/);
  assert.match(snow, /0 runs retained/);
  assert.match(html, /<span class="badge unknown"[^>]*>unknown<\/span>/);
  assert.match(html, /<td class="result-cell"[^>]*>14 passed<\/td>/);
});
