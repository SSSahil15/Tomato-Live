import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { normalizeApiBaseUrl, resolveApiUrl } from '../src/lib/apiUrl.ts';
import { buildSafeCurlCommand } from '../src/lib/openapi.ts';
import type { ParsedEndpoint } from '../src/types/openapi.ts';

test('normalizeApiBaseUrl trims whitespace and trailing slashes', () => {
  assert.equal(normalizeApiBaseUrl(undefined), '');
  assert.equal(normalizeApiBaseUrl(''), '');
  assert.equal(normalizeApiBaseUrl('   '), '');
  assert.equal(normalizeApiBaseUrl('https://tomato-api.onrender.com/'), 'https://tomato-api.onrender.com');
  assert.equal(normalizeApiBaseUrl('  https://tomato-api.onrender.com///  '), 'https://tomato-api.onrender.com');
});

test('resolveApiUrl preserves relative paths when base URL is unset', () => {
  assert.equal(resolveApiUrl('/health', ''), '/health');
  assert.equal(resolveApiUrl('/ready', undefined), '/ready');
  assert.equal(resolveApiUrl('/openapi.json', null), '/openapi.json');
  assert.equal(resolveApiUrl('api/orders?status=READY', ''), '/api/orders?status=READY');
});

test('resolveApiUrl joins external base URL without double slashes and preserves query params', () => {
  const base = 'https://tomato-api.onrender.com/';
  assert.equal(resolveApiUrl('/health', base), 'https://tomato-api.onrender.com/health');
  assert.equal(resolveApiUrl('/ready', base), 'https://tomato-api.onrender.com/ready');
  assert.equal(resolveApiUrl('/openapi.json', base), 'https://tomato-api.onrender.com/openapi.json');
  assert.equal(
    resolveApiUrl('/api/orders/ord-123/track?foo=bar&baz=1', base),
    'https://tomato-api.onrender.com/api/orders/ord-123/track?foo=bar&baz=1',
  );
  assert.equal(
    resolveApiUrl('api/auth/token', base),
    'https://tomato-api.onrender.com/api/auth/token',
  );
  assert.equal(
    resolveApiUrl('https://other.example.com/custom', base),
    'https://other.example.com/custom',
  );
});

test('buildSafeCurlCommand uses configured API base URL when provided', () => {
  const endpoint: ParsedEndpoint = {
    id: 'GET /api/orders/{order_id}/track',
    method: 'GET',
    path: '/api/orders/{order_id}/track',
    tag: 'orders',
    summary: 'Track order',
    description: '',
    parameters: [],
    pathParams: [],
    queryParams: [],
    headerParams: [],
    requestSchema: null,
    requiresAuth: true,
    isSse: true,
  };
  const cmd = buildSafeCurlCommand(
    endpoint,
    '/api/orders/ord-1/track',
    {},
    '',
    'https://tomato-api.onrender.com/',
  );
  assert.ok(cmd.includes("  -H 'Authorization: Bearer <ACCESS_TOKEN>'"));
  assert.ok(cmd.includes("  -- 'https://tomato-api.onrender.com/api/orders/ord-1/track'"));
});

test('portal/vercel.json configures SPA fallback rewrite', () => {
  const raw = readFileSync(new URL('../vercel.json', import.meta.url), 'utf8');
  const parsed = JSON.parse(raw) as { rewrites?: Array<{ source?: string; destination?: string }> };
  assert.ok(Array.isArray(parsed.rewrites) && parsed.rewrites.length > 0);
  assert.deepEqual(parsed.rewrites[0], {
    source: '/(.*)',
    destination: '/index.html',
  });
});

test('useOrderTracking keeps Authorization Bearer header on SSE fetch using apiUrl', () => {
  const hookSource = readFileSync(new URL('../src/hooks/useOrderTracking.ts', import.meta.url), 'utf8');
  assert.ok(hookSource.includes("apiUrl(`/api/orders/${encodeURIComponent(orderId)}/track`)"));
  assert.ok(hookSource.includes('Authorization: `Bearer ${currentToken}`'));
  assert.ok(!hookSource.includes('?token='));
});
