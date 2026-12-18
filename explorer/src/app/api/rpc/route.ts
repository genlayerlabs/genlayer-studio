import { isIP } from 'node:net';

const BACKEND_URL = process.env.BACKEND_URL || 'http://localhost:4000';
const MAX_BYTES = 2048;
const windows = new Map<string, { until: number; count: number }>();

// Enable only behind an append-mode ALB with no direct public pod access.
// Client-supplied leftmost entries must never determine the caller.
function clientAddress(request: Request) {
  if (process.env.EXPLORER_TRUST_ALB !== 'true') return null;
  const last = request.headers.get('x-forwarded-for')?.split(',').pop()?.trim();
  return last && isIP(last) ? last : null;
}

function admit(identity: string) {
  const now = Date.now();
  const entry = windows.get(identity);
  if (entry && entry.until > now) return ++entry.count <= 30;
  windows.delete(identity);
  while (windows.size >= 4096) {
    const first = windows.entries().next().value;
    if (!first || first[1].until > now) return false;
    windows.delete(first[0]);
  }
  windows.set(identity, { until: now + 60_000, count: 1 });
  return true;
}

async function parseRequest(request: Request) {
  const reader = request.body?.getReader();
  if (!reader) return null;
  const buffer = new Uint8Array(MAX_BYTES);
  let size = 0;
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    if (size + value.length > MAX_BYTES) {
      await reader.cancel();
      return null;
    }
    buffer.set(value, size);
    size += value.length;
  }
  const body = JSON.parse(new TextDecoder().decode(buffer.subarray(0, size)));
  if (
    body?.jsonrpc !== '2.0' ||
    body.method !== 'gen_getContractSchema' ||
    !(Number.isSafeInteger(body.id) || typeof body.id === 'string') ||
    !Array.isArray(body.params) || body.params.length !== 1 ||
    typeof body.params[0] !== 'string' || !/^0x[0-9a-f]{40}$/i.test(body.params[0])
  ) return null;
  return { jsonrpc: '2.0', method: 'gen_getContractSchema', params: [body.params[0]], id: body.id };
}

export async function POST(request: Request) {
  const address = clientAddress(request);
  if (!admit(address ?? 'shared')) {
    return Response.json({ error: { message: 'Too many requests' } }, {
      status: 429, headers: { 'Retry-After': '60' },
    });
  }
  const body = await parseRequest(request).catch(() => null);
  if (!body) return Response.json({ error: { message: 'Invalid schema request' } }, { status: 400 });

  const headers = new Headers({ 'Content-Type': 'application/json' });
  if (address) headers.set('X-Forwarded-For', address);
  try {
    const res = await fetch(`${BACKEND_URL}/api`, {
      method: 'POST', headers, body: JSON.stringify(body),
      redirect: 'error', signal: AbortSignal.timeout(30_000),
    });
    return Response.json(await res.json(), { status: res.status });
  } catch {
    return Response.json({ error: { message: 'Schema unavailable' } }, { status: 502 });
  }
}
