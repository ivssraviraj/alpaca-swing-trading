import assert from 'node:assert/strict';
import { afterEach, beforeEach, test } from 'node:test';
import { DatabaseSync } from 'node:sqlite';
import { readFileSync } from 'node:fs';
import { expectedSlots, eligible, classification, handleRequest, tick } from './worker.mjs';

const time = (s) => Date.parse(s);
const originalFetch = globalThis.fetch, originalNow = Date.now;
let db, env, now, posts;

// Exercise the actual SQL and uniqueness constraints without a Cloudflare account.
function statement(sql, args = []) {
  const stmt = db.prepare(sql);
  return {
    bind(...bound) { return statement(sql, bound); },
    async run() { return { meta: { changes: stmt.run(...args).changes } }; },
    async all() { return { results: stmt.all(...args) }; },
    async first() { return stmt.get(...args) || null; },
  };
}

beforeEach(() => {
  db = new DatabaseSync(':memory:');
  db.exec(readFileSync(new URL('./schema.sql', import.meta.url), 'utf8'));
  now = time('2026-11-30T14:33:10Z');
  Date.now = () => now;
  env = { ENABLED: 'true', TARGET: 'observe', ACTIVE_FROM: '2026-11-30T14:00:00Z',
    GITHUB_TOKEN: 'fixture', RECEIPT_TOKEN: 'receipt-fixture', MONITOR_TOKEN: 'monitor-fixture',
    DB: { prepare: statement } };
  posts = [];
  globalThis.fetch = async (url, init) => {
    assert.match(url, /^https:\/\/api.github.com\/repos\/ivssraviraj\/alpaca-swing-trading\//);
    if (init.method === 'POST') {
      posts.push(JSON.parse(init.body));
      return Response.json({ workflow_run_id: 123 });
    }
    return Response.json(url.includes('/jobs?') ? { jobs: [{ started_at: '2026-11-30T14:33:20Z' }] } :
      { created_at: '2026-11-30T14:33:12Z', conclusion: null });
  };
});
afterEach(() => { db.close(); globalThis.fetch = originalFetch; Date.now = originalNow; });

function slots(day) {
  return expectedSlots('observe', time(`${day}T00:00:00Z`), time(`${day}T23:59:59Z`));
}

test('NYSE holidays, early close, DST and actual month counts', () => {
  assert.equal(slots('2026-11-23').length, 26);
  assert.equal(slots('2026-11-27').length, 14);
  assert.equal(slots('2026-11-26').length, 0);
  assert.equal(slots('2026-11-28').length, 0);
  assert.equal(new Date(slots('2026-03-06')[0].due).toISOString(), '2026-03-06T14:33:00.000Z');
  assert.equal(new Date(slots('2026-03-09')[0].due).toISOString(), '2026-03-09T13:33:00.000Z');
  assert.equal(new Date(slots('2026-11-02')[0].due).toISOString(), '2026-11-02T14:33:00.000Z');
  assert.equal(expectedSlots('observe', time('2026-11-01'), time('2026-12-01') - 1).length, 508);
  assert.equal(expectedSlots('observe', time('2026-12-01'), time('2027-01-01') - 1).length, 2624);
  assert.throws(() => slots('2028-01-03'), /calendar/);
});

test('extended checks span the next trade date and respect shutdowns', () => {
  assert.equal(expectedSlots('observe', time('2026-12-07T01:00:00Z'), time('2026-12-08T01:00:00Z') - 1).length, 96);
  assert.equal(slots('2026-12-12').length, 4); // Friday 7 p.m. ET hour.
  assert.equal(slots('2026-12-25').length, 0);
  assert.equal(slots('2026-12-24').length, 116); // Includes the previous trade date's last hour.
  assert.equal(new Date(slots('2027-03-15')[0].due).toISOString(), '2027-03-15T00:03:00.000Z');
});

test('weekend probe has 96 slots and old ticks cannot masquerade as new slots', () => {
  const probe = expectedSlots('probe', time('2026-11-28'), time('2026-11-29') - 1);
  assert.equal(probe.length, 96);
  assert.equal(eligible(probe[1], probe[0].due, probe[1].due), false);
  assert.equal(eligible(probe[0], probe[0].due, probe[0].deadline), false);
});

test('concurrent deliveries and sequential redelivery dispatch once', async () => {
  const event = { scheduledTime: time('2026-11-30T14:33:00Z') };
  await Promise.all([tick(event, env), tick(event, env)]);
  await tick(event, env);
  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0], { ref: 'main', inputs: { mode: 'observe', scheduled_for: '2026-11-30T14:33:00.000Z' } });
  const row = db.prepare('SELECT * FROM slots').get();
  assert.equal(row.run_id, '123');
  assert.equal(row.attempts, 1);
  assert.equal(row.job_started_at, '2026-11-30T14:33:20Z');
});

test('uncertain delivery retries original timestamp only once within deadline', async () => {
  globalThis.fetch = async (_url, init) => {
    if (init.method === 'POST') posts.push(JSON.parse(init.body));
    throw Error('Network unavailable');
  };
  await tick({ scheduledTime: now - 10_000 }, env);
  now += 60_000;
  await tick({ scheduledTime: now - 10_000 }, env);
  now += 60_000;
  await tick({ scheduledTime: now - 10_000 }, env);
  assert.equal(posts.length, 2);
  assert.deepEqual(posts[0], posts[1]);
  now += 60_000;
  await tick({ scheduledTime: now - 10_000 }, env);
  assert.equal(posts.length, 2);
  assert.equal(classification(db.prepare('SELECT * FROM slots').get(), now), 'MISSING_RUN_RECORD');
});

test('recovery records missed slots without replaying them', async () => {
  now = time('2026-11-30T15:21:00Z');
  await tick({ scheduledTime: now }, env);
  assert.equal(posts.length, 0);
  assert.equal(db.prepare('SELECT count(*) AS n FROM slots').get().n, 4);
  assert.equal(classification(db.prepare('SELECT * FROM slots LIMIT 1').get(), now), 'MISSING_RUN_RECORD');
});

test('disabled setup makes no dispatch or database changes', async () => {
  await tick({ scheduledTime: now }, { ...env, ENABLED: 'false' });
  assert.equal(posts.length, 0);
  assert.equal(db.prepare('SELECT count(*) AS n FROM slots').get().n, 0);
});

test('local configuration defaults to disabled probe', async () => {
  const config = JSON.parse(readFileSync(new URL('./wrangler.jsonc', import.meta.url), 'utf8'));
  assert.equal(config.vars.ENABLED, 'false');
  assert.equal(config.vars.TARGET, 'probe');
  await tick({ scheduledTime: now }, { ...env, ...config.vars });
  assert.equal(posts.length, 0);
});

test('weekend dummy dispatch records the exact slot without invoking the engine', async () => {
  now = time('2026-11-29T14:31:10Z');
  env = { ...env, TARGET: 'probe', ACTIVE_FROM: '2026-11-29T14:30:00Z' };
  const mockFetch = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    if (init.method === 'POST') {
      assert.match(url, /actions\/workflows\/cloudflare-probe.yml\/dispatches$/);
      return mockFetch(url, init);
    }
    return Response.json(url.includes('/jobs?') ? { jobs: [{ started_at: '2026-11-29T14:31:20Z' }] } :
      { created_at: '2026-11-29T14:31:12Z', conclusion: 'success' });
  };
  await tick({ scheduledTime: now - 10_000 }, env);
  assert.deepEqual(posts, [{ ref: 'main', inputs: { scheduled_for: '2026-11-29T14:31:00.000Z' } }]);
  const response = await handleRequest(new Request('https://fixture/status', {
    headers: { Authorization: 'Bearer monitor-fixture' },
  }), env);
  const { slots } = await response.json();
  assert.equal(slots[0].status, 'PROBE_SUCCESS');
  assert.equal(slots[0].due_utc, posts[0].inputs.scheduled_for);
  assert.equal(slots[0].run_id, '123');
  assert.equal(slots[0].creation_to_job_seconds, 8);
});

test('fresh clock ticks cannot hide GitHub status outages from health monitoring', async () => {
  await tick({ scheduledTime: now - 10_000 }, env);
  now += 3 * 60_000;
  globalThis.fetch = async () => { throw Error('unavailable'); };
  await tick({ scheduledTime: now }, env);
  const response = await handleRequest(new Request('https://fixture/health'), env);
  assert.equal(response.status, 503);
  assert.equal((await response.json()).recent_failed_slots, 1);
});

test('authenticated completion is monotonic and reports bot gate distinctly', async () => {
  await tick({ scheduledTime: now - 10_000 }, env);
  const receipt = { scheduled_for: '2026-11-30T14:33:00+00:00', github_run_id: '123',
    status: 'COMPLETED', engine_status: 'ENTRY_FREEZE', scanned: 0 };
  function request(body, token = 'receipt-fixture') {
    return new Request('https://fixture.workers.dev/receipt', { method: 'POST',
      headers: { Authorization: `Bearer ${token}` }, body: JSON.stringify(body) });
  }
  assert.equal((await handleRequest(request(receipt, 'wrong'), env)).status, 404);
  assert.equal((await handleRequest(request(receipt), env)).status, 200);
  assert.equal((await handleRequest(request({ ...receipt, status: 'STARTED' }), env)).status, 200);
  const row = db.prepare('SELECT * FROM slots').get();
  assert.equal(classification(row, now), 'BOT_GATE_OR_EMPTY_SCAN');
  assert.equal(JSON.parse(row.receipt).engine_status, 'ENTRY_FREEZE');
});

test('health exposes clock failure and status requires separate credential', async () => {
  await tick({ scheduledTime: now - 10_000 }, env);
  assert.equal((await handleRequest(new Request('https://fixture/health'), env)).status, 200);
  now += 3 * 60_000;
  assert.equal((await handleRequest(new Request('https://fixture/health'), env)).status, 503);
  assert.equal((await handleRequest(new Request('https://fixture/status'), env)).status, 404);
});

test('a successful run with zero evaluated setups is visible in scheduler status', () => {
  const receipt = JSON.stringify({
    status: 'COMPLETED', scanned: 100, pattern_evaluated: 0,
  });
  assert.equal(classification({ receipt }, now), 'NO_SETUPS_EVALUATED');
});

test('paper execution dispatches explicitly and records its own receipt', async () => {
  env.TARGET = 'paper-execute';
  await tick({ scheduledTime: now - 10_000 }, env);
  assert.deepEqual(posts[0].inputs, {
    mode: 'paper-execute', scheduled_for: '2026-11-30T14:33:00.000Z',
  });
  const receipt = { ...posts[0].inputs, github_run_id: 123, status: 'COMPLETED', scanned: 100 };
  const response = await handleRequest(new Request('https://fixture/receipt', {
    method: 'POST', headers: { Authorization: 'Bearer receipt-fixture' },
    body: JSON.stringify(receipt),
  }), env);
  assert.equal(response.status, 200);
  assert.equal(classification(db.prepare('SELECT * FROM slots').get(), now), 'ENGINE_COMPLETED');
});

test('regular slots cover every completed five-minute candle while extended cadence stays unchanged', () => {
  const first = time('2026-12-09T14:33:00Z');
  const result = expectedSlots('paper-execute', first, time('2026-12-09T21:20:00Z'));
  assert.deepEqual(result.slice(0, 3).map(slot => (slot.due - first) / 60_000), [0, 5, 10]);
  assert.equal(result[0].deadline - first, 120_000);
  assert.equal(result.filter(slot => slot.due < time('2026-12-09T21:00:00Z')).length, 78);
  assert.deepEqual(result.slice(-2).map(slot => new Date(slot.due).toISOString()),
    ['2026-12-09T21:03:00.000Z', '2026-12-09T21:18:00.000Z']);
});
