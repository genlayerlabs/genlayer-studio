import assert from 'node:assert/strict';
import { test, mock } from 'node:test';
import { POST } from '../src/app/api/rpc/route.ts';

const message = { jsonrpc: '2.0', method: 'gen_getContractSchema', id: 1, params: ['0x' + 'a'.repeat(40)] };
const call = body => POST(new Request('https://example.test/api/rpc', {
  method: 'POST', body: JSON.stringify(body),
  headers: { 'x-forwarded-for': '198.51.100.1, 192.0.2.3', 'x-api-key': 'fixture' },
}));

test('only schema reads reach the upstream, with a reconstructed request', async () => {
  const fetch = mock.method(globalThis, 'fetch', async () => Response.json({result: {}}, {status: 200}));
  delete process.env.EXPLORER_TRUST_ALB;
  for (const bad of [[message], {...message, method: 'unknown'}, {...message, params: []},
    {...message, params: ['invalid']}, {...message, id: 'a'.repeat(2049)}]) {
    assert.equal((await call(bad)).status, 400);
  }
  assert.equal(fetch.mock.callCount(), 0);
  await call(message);
  assert.equal(fetch.mock.calls[0].arguments[1].headers.has('x-forwarded-for'), false);
  process.env.EXPLORER_TRUST_ALB = 'true';
  await call({...message, extra: 'ignored'});
  const opts = fetch.mock.calls[1].arguments[1];
  assert.deepEqual(JSON.parse(opts.body), message);
  assert.equal(opts.headers.get('x-forwarded-for'), '192.0.2.3');
  assert.equal(opts.headers.has('x-api-key'), false);
  for (let i = 1; i < 30; i++) assert.equal((await call(message)).status, 200);
  assert.equal((await call(message)).status, 429);
  mock.restoreAll();
});
