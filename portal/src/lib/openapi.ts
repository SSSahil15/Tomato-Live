import { getApiBaseUrl, resolveApiUrl } from './apiUrl.ts';
import type {
  HttpMethod,
  OpenApiDocument,
  OpenApiOperation,
  OpenApiParameter,
  OpenApiSchema,
  ParsedEndpoint,
} from '@/types/openapi';

const HTTP_METHODS: readonly HttpMethod[] = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE'];

const PUBLIC_PATHS = new Set<string>([
  '/health',
  '/ready',
  '/api/auth/register',
  '/api/auth/token',
  '/api/payments/webhook',
  '/api/eval/actors',
]);

export function resolveSchema(
  schema: OpenApiSchema | undefined,
  doc: OpenApiDocument,
  seen = new Set<string>(),
): OpenApiSchema | null {
  if (!schema) {
    return null;
  }
  if (schema.$ref) {
    if (seen.has(schema.$ref)) {
      return null;
    }
    const prefix = '#/components/schemas/';
    if (!schema.$ref.startsWith(prefix)) {
      return null;
    }
    const name = schema.$ref.slice(prefix.length);
    const next = doc.components?.schemas?.[name];
    if (!next) {
      return null;
    }
    const nextSeen = new Set(seen);
    nextSeen.add(schema.$ref);
    return resolveSchema(next, doc, nextSeen);
  }
  if (schema.anyOf && schema.anyOf.length > 0) {
    const nonNull = schema.anyOf.find((s) => s.type !== 'null');
    if (nonNull) {
      return resolveSchema(nonNull, doc, seen);
    }
  }
  if (schema.oneOf && schema.oneOf.length > 0) {
    const nonNull = schema.oneOf.find((s) => s.type !== 'null');
    if (nonNull) {
      return resolveSchema(nonNull, doc, seen);
    }
  }
  return schema;
}

export function buildSampleFromSchema(
  schema: OpenApiSchema | null,
  doc: OpenApiDocument,
  depth = 0,
): unknown {
  if (!schema || depth > 4) {
    return undefined;
  }
  const resolved = resolveSchema(schema, doc);
  if (!resolved) {
    return undefined;
  }
  if (resolved.example !== undefined) {
    return resolved.example;
  }
  if (resolved.default !== undefined) {
    return resolved.default;
  }
  if (resolved.const !== undefined) {
    return resolved.const;
  }
  if (resolved.enum && resolved.enum.length > 0) {
    return resolved.enum[0];
  }

  const primaryType = Array.isArray(resolved.type)
    ? resolved.type.find((t) => t !== 'null')
    : resolved.type;

  if (primaryType === 'object' || resolved.properties) {
    const out: Record<string, unknown> = {};
    const props = resolved.properties ?? {};
    const requiredSet = new Set(resolved.required ?? []);
    for (const [key, propSchema] of Object.entries(props)) {
      if (requiredSet.has(key) || Object.keys(out).length < 6) {
        const val = buildSampleFromSchema(propSchema, doc, depth + 1);
        if (val !== undefined) {
          out[key] = val;
        }
      }
    }
    return out;
  }
  if (primaryType === 'array') {
    const itemSample = resolved.items ? buildSampleFromSchema(resolved.items, doc, depth + 1) : undefined;
    return itemSample !== undefined ? [itemSample] : [];
  }
  if (primaryType === 'integer') {
    return resolved.minimum ?? 0;
  }
  if (primaryType === 'number') {
    return resolved.minimum ?? 0;
  }
  if (primaryType === 'boolean') {
    return false;
  }
  if (primaryType === 'string') {
    if (resolved.format === 'date-time') {
      return new Date().toISOString();
    }
    return '';
  }
  return null;
}

export function parseOpenApiEndpoints(doc: OpenApiDocument): ParsedEndpoint[] {
  const endpoints: ParsedEndpoint[] = [];

  for (const [path, pathItem] of Object.entries(doc.paths ?? {})) {
    for (const [rawMethod, op] of Object.entries(pathItem ?? {})) {
      const method = rawMethod.toUpperCase() as HttpMethod;
      if (!HTTP_METHODS.includes(method)) {
        continue;
      }
      const operation = op as OpenApiOperation;
      const params: OpenApiParameter[] = operation.parameters ?? [];
      const pathParams = params.filter((p) => p.in === 'path');
      const queryParams = params.filter((p) => p.in === 'query');
      const headerParams = params.filter(
        (p) => p.in === 'header' && p.name.toLowerCase() !== 'authorization',
      );
      const rawBodySchema = operation.requestBody?.content?.['application/json']?.schema;
      const requestSchema = resolveSchema(rawBodySchema, doc);
      const hasSecurity = Array.isArray(operation.security) && operation.security.length > 0;
      const requiresAuth = hasSecurity || !PUBLIC_PATHS.has(path);

      endpoints.push({
        id: `${method} ${path}`,
        method,
        path,
        tag: operation.tags?.[0] ?? 'general',
        summary: operation.summary ?? `${method} ${path}`,
        description: operation.description ?? '',
        parameters: params,
        pathParams,
        queryParams,
        headerParams,
        requestSchema,
        requiresAuth,
        isSse: path.endsWith('/track'),
      });
    }
  }

  return endpoints.sort((a, b) => a.tag.localeCompare(b.tag) || a.path.localeCompare(b.path) || a.method.localeCompare(b.method));
}

export function buildResolvedUrl(
  endpoint: ParsedEndpoint,
  pathValues: Record<string, string>,
  queryValues: Record<string, string>,
): string {
  let resolvedPath = endpoint.path;
  for (const param of endpoint.pathParams) {
    const val = pathValues[param.name]?.trim() || `{${param.name}}`;
    resolvedPath = resolvedPath.replace(`{${param.name}}`, encodeURIComponent(val));
  }
  const search = new URLSearchParams();
  for (const param of endpoint.queryParams) {
    const val = queryValues[param.name]?.trim();
    if (val) {
      search.set(param.name, val);
    }
  }
  const qs = search.toString();
  return qs ? `${resolvedPath}?${qs}` : resolvedPath;
}

function redactSensitiveJsonForCurl(rawBody: string): string {
  try {
    const parsed = JSON.parse(rawBody) as unknown;
    const scrub = (node: unknown): unknown => {
      if (Array.isArray(node)) {
        return node.map(scrub);
      }
      if (node && typeof node === 'object') {
        const out: Record<string, unknown> = {};
        for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
          if (/password|secret|token|signature/i.test(k)) {
            out[k] = `<${k.toUpperCase()}>`;
          } else {
            out[k] = scrub(v);
          }
        }
        return out;
      }
      return node;
    };
    return JSON.stringify(scrub(parsed));
  } catch {
    return rawBody;
  }
}

/**
 * POSIX-safe single-quote shell escaping.
 * Prevents command substitution ($(), backticks), quote breakouts, backslashes,
 * semicolons, newlines, and Unicode control surprises when pasting cURL commands.
 */
export function posixShellQuote(value: string): string {
  const sanitized = value.replace(/\0/g, '');
  return `'${sanitized.replace(/'/g, "'\\''")}'`;
}

const SENSITIVE_HEADER_PATTERN = /^(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-signature)$/i;

export function buildSafeCurlCommand(
  endpoint: ParsedEndpoint,
  urlPath: string,
  headerValues: Record<string, string>,
  bodyText: string,
  apiBaseUrl?: string | null,
): string {
  const configuredBase = apiBaseUrl !== undefined ? apiBaseUrl : getApiBaseUrl();
  const origin =
    typeof window !== 'undefined' ? window.location.origin : 'http://localhost:8000';
  const fullUrl = resolveApiUrl(urlPath, configuredBase || origin);
  const parts: string[] = [`curl -X ${posixShellQuote(endpoint.method)}`];

  if (endpoint.requiresAuth) {
    parts.push(`  -H ${posixShellQuote('Authorization: Bearer <ACCESS_TOKEN>')}`);
  }
  for (const [name, value] of Object.entries(headerValues)) {
    const cleanName = name.trim();
    const trimmed = value.trim();
    if (!cleanName || !trimmed) {
      continue;
    }
    const safeVal =
      SENSITIVE_HEADER_PATTERN.test(cleanName) || /secret|token|password|signature/i.test(cleanName)
        ? `<${cleanName.toUpperCase().replace(/[^A-Z0-9_]/g, '_')}>`
        : trimmed;
    parts.push(`  -H ${posixShellQuote(`${cleanName}: ${safeVal}`)}`);
  }

  if (endpoint.method !== 'GET' && endpoint.method !== 'DELETE' && bodyText.trim()) {
    parts.push(`  -H ${posixShellQuote('Content-Type: application/json')}`);
    const redacted = redactSensitiveJsonForCurl(bodyText.trim());
    parts.push(`  -d ${posixShellQuote(redacted)}`);
  }

  // Use `--` before the URL so a leading hyphen can never be parsed as a curl flag.
  parts.push(`  -- ${posixShellQuote(fullUrl)}`);

  return parts.join(' \\\n');
}

export function getStatusHint(status: number): string | null {
  switch (status) {
    case 400:
      return 'Bad Request — check required headers (e.g. Idempotency-Key) and parameters.';
    case 401:
      return 'Unauthorized — sign in or refresh your session token.';
    case 403:
      return 'Forbidden — your current role does not have permission for this resource.';
    case 404:
      return 'Not Found — verify the resource ID and that the endpoint is enabled.';
    case 409:
      return 'Conflict — state machine violation, duplicate idempotency key mismatch, expired offer, or capacity limit.';
    case 422:
      return 'Validation Error — review field types and constraints in the JSON body.';
    case 429:
      return 'Rate Limited — wait for the Retry-After interval before retrying.';
    case 500:
      return 'Internal Server Error — check backend logs for details.';
    default:
      return null;
  }
}
