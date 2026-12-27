import assert from 'node:assert/strict';
import test from 'node:test';

import { buildSafeCurlCommand, posixShellQuote } from '../src/lib/openapi.ts';
import { SseParser } from '../src/lib/sseParser.ts';
import type { ParsedEndpoint } from '../src/types/openapi.ts';

function makeEndpoint(overrides: Partial<ParsedEndpoint> = {}): ParsedEndpoint {
  return {
    id: 'POST /api/orders',
    method: 'POST',
    path: '/api/orders',
    tag: 'orders',
    summary: 'Create order',
    description: '',
    parameters: [],
    pathParams: [],
    queryParams: [],
    headerParams: [],
    requestSchema: null,
    requiresAuth: true,
    isSse: false,
    ...overrides,
  };
}

test('posixShellQuote safely escapes dangerous shell metacharacters', () => {
  const inputs = [
    "simple",
    "it's a test",
    'double "quoted" value',
    '`whoami`',
    '$(id -u)',
    'a; rm -rf /',
    'line1\nline2',
    'back\\slash',
    'unicode-é-日本語-🍅',
    '--output=/etc/passwd',
    'null\0byte',
  ];

  for (const input of inputs) {
    const quoted = posixShellQuote(input);
    assert.ok(quoted.startsWith("'"), `Expected leading single quote for ${input}`);
    assert.ok(quoted.endsWith("'"), `Expected trailing single quote for ${input}`);
    assert.ok(!quoted.includes('\0'), 'Null byte must be stripped');
    // Inside POSIX single quotes, no unescaped single quote may remain
    const inner = quoted.slice(1, -1).replace(/'\\''/g, '');
    assert.ok(!inner.includes("'"), `Unescaped single quote found in ${quoted}`);
  }
});

test('buildSafeCurlCommand prevents shell injection and redacts secrets', () => {
  const endpoint = makeEndpoint();
  const cmd = buildSafeCurlCommand(
    endpoint,
    "/api/orders?note=$(whoami)&q=`id`;echo+pwned",
    {
      'X-Custom-Header': "val'$(touch /tmp/pwned)\nline2",
      'X-Signature': 't=123,v1=real-hmac-secret',
      'Authorization': 'Bearer super-secret-jwt',
      'X-API-Key': 'raw-api-key',
    },
    JSON.stringify({
      password: 'my-secret-password',
      token: 'my-secret-token',
      notes: "hello 'world' $(id)",
    }),
  );

  // Every argument must use single-quote POSIX escaping, never double quotes around raw input
  assert.ok(cmd.includes("curl -X 'POST'"));
  assert.ok(cmd.includes("  -H 'Authorization: Bearer <ACCESS_TOKEN>'"));
  assert.ok(cmd.includes("  -H 'X-Signature: <X_SIGNATURE>'"));
  assert.ok(cmd.includes("  -H 'X-API-Key: <X_API_KEY>'"));
  assert.ok(cmd.includes("  -- 'http://localhost:8000/api/orders?note=$(whoami)&q=`id`;echo+pwned'"));

  // Real secrets must never appear
  assert.ok(!cmd.includes('real-hmac-secret'));
  assert.ok(!cmd.includes('super-secret-jwt'));
  assert.ok(!cmd.includes('raw-api-key'));
  assert.ok(!cmd.includes('my-secret-password'));
  assert.ok(!cmd.includes('my-secret-token'));
  assert.ok(cmd.includes('<PASSWORD>'));
  assert.ok(cmd.includes('<TOKEN>'));
});

test('SseParser parses multiline data, keepalive comments, and chunk boundaries', () => {
  const parser = new SseParser();

  const f1 = parser.push(': keepalive\n\nevent: location_update\n');
  assert.equal(f1.length, 1);
  assert.equal(f1[0].type, 'comment');

  const f2 = parser.push('data: {"lat":12.97,\n');
  assert.equal(f2.length, 0);

  const f3 = parser.push('data: "lng":77.59}\n\n');
  assert.equal(f3.length, 1);
  assert.equal(f3[0].type, 'event');
  if (f3[0].type === 'event') {
    assert.equal(f3[0].event, 'location_update');
    assert.equal(f3[0].data, '{"lat":12.97,\n"lng":77.59}');
  }
});
