import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { Miniflare, Response } from 'miniflare';

const read = (file) => readFileSync(new URL(file, import.meta.url), 'utf8');
const config = JSON.parse(read('./wrangler.jsonc'));

async function withRuntime(outbound, check) {
  // Use the actual Workers fetch implementation, not Node's mocked fetch.
  // Every outbound request is intercepted locally; no real API or secret is used.
  const mf = new Miniflare({
    cf: false, telemetry: { enabled: false }, enableDevRegistry: false,
    workers: [{
      config: {
        name: 'scheduler-runtime-test',
        compatibilityDate: config.compatibility_date,
        compatibilityFlags: config.compatibility_flags || [],
        manifest: {
          mainModule: 'fixture.mjs', modulesRoot: '/',
          modules: {
            'fixture.mjs': { type: 'esm', contents: `
              import { tick } from './worker.mjs';
              export default { async fetch(request, env) {
                const originalNow = Date.now;
                const now = Date.parse('2026-12-02T05:16:10Z');
                Date.now = () => now;
                try {
                  await tick({ scheduledTime: now - 10000 }, env, now);
                  return Response.json(await env.DB.prepare('SELECT * FROM slots').first());
                } finally { Date.now = originalNow; }
              } };
            ` },
            'worker.mjs': { type: 'esm', contents: read('./worker.mjs') },
            'calendar.json': { type: 'json', contents: read('./calendar.json') },
          },
        },
        env: {
          DB: { type: 'd1', id: 'runtime-fixture' },
          ENABLED: { type: 'text', value: 'true' },
          TARGET: { type: 'text', value: 'probe' },
          ACTIVE_FROM: { type: 'text', value: '2026-12-02T05:15:00Z' },
          GITHUB_TOKEN: { type: 'text', value: 'runtime-fixture-token' },
        },
      },
      dev: { outboundService: { type: 'fetcher', handler: outbound } },
    }],
  });
  try {
    const db = await mf.getD1Database('DB');
    for (const sql of read('./schema.sql').split(';').filter((sql) => sql.trim())) {
      await db.prepare(sql).run();
    }
    const response = await mf.dispatchFetch('https://fixture.test');
    assert.equal(response.status, 200);
    await check(await response.json());
  } finally { await mf.dispose(); }
}

test('pinned Workers runtime dispatches and reconciles a dummy slot', async () => {
  const requests = [];
  await withRuntime(async (request) => {
    requests.push(request.url);
    assert.equal(new URL(request.url).origin, 'https://api.github.com');
    if (request.method === 'POST') {
      assert.match(request.url, /\/cloudflare-probe.yml\/dispatches$/);
      assert.deepEqual(await request.json(), {
        ref: 'main', inputs: { scheduled_for: '2026-12-02T05:16:00.000Z' },
      });
      return Response.json({ workflow_run_id: 123 });
    }
    return Response.json(request.url.includes('/jobs?')
      ? { jobs: [{ started_at: '2026-12-02T05:16:20Z' }] }
      : { created_at: '2026-12-02T05:16:12Z', conclusion: 'success' });
  }, (row) => {
    assert.equal(row.run_id, '123');
    assert.equal(row.conclusion, 'success');
    assert.equal(row.last_error, null);
    assert.equal(requests.length, 3);
  });
});

test('pinned Workers runtime rejects redirects without forwarding credentials', async () => {
  const requests = [];
  await withRuntime(async (request) => {
    requests.push(request.url);
    return new Response(null, { status: 302, headers: { Location: 'https://unexpected.fixture' } });
  }, (row) => {
    assert.equal(row.run_id, null);
    assert.equal(row.last_error, 'GITHUB_HTTP_302');
    assert.equal(row.attempts, 1);
    assert.equal(requests.length, 1);
    assert.equal(new URL(requests[0]).origin, 'https://api.github.com');
  });
});
