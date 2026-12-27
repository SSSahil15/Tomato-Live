import {
  Check,
  Copy,
  KeyRound,
  Lock,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  Sparkles,
} from 'lucide-react';
import { useCallback, useEffect, useMemo, useState } from 'react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { useAuth } from '@/context/AuthContext';
import { apiUrl } from '@/lib/apiUrl';
import {
  buildResolvedUrl,
  buildSafeCurlCommand,
  buildSampleFromSchema,
  getStatusHint,
  parseOpenApiEndpoints,
} from '@/lib/openapi';
import type { OpenApiDocument, ParsedEndpoint, PlaygroundResponse } from '@/types/openapi';

const METHOD_STYLES: Record<string, string> = {
  GET: 'bg-healthy-subtle text-healthy border-healthy/25',
  POST: 'bg-primary-subtle text-primary border-primary/25',
  PUT: 'bg-warning-subtle text-warning border-warning/25',
  PATCH: 'bg-warning-subtle text-warning border-warning/25',
  DELETE: 'bg-primary-subtle text-primary border-primary/30',
};

const INPUT_CLASS =
  'flex h-9 w-full rounded-md border border-border bg-background px-3 py-1.5 font-mono text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

function getStatusBadgeVariant(status: number): 'healthy' | 'warning' | 'primary' | 'neutral' {
  if (status >= 200 && status < 300) {
    return 'healthy';
  }
  if (status >= 400 && status < 500) {
    return 'warning';
  }
  if (status >= 500 || status === 0) {
    return 'primary';
  }
  return 'neutral';
}

export function PlaygroundPage() {
  const { token, isAuthenticated, user, handleUnauthorized } = useAuth();
  const [schemaDoc, setSchemaDoc] = useState<OpenApiDocument | null>(null);
  const [endpoints, setEndpoints] = useState<ParsedEndpoint[]>([]);
  const [schemaLoading, setSchemaLoading] = useState(true);
  const [schemaError, setSchemaError] = useState<string | null>(null);

  const [search, setSearch] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);

  const [pathValues, setPathValues] = useState<Record<string, string>>({});
  const [queryValues, setQueryValues] = useState<Record<string, string>>({});
  const [headerValues, setHeaderValues] = useState<Record<string, string>>({});
  const [bodyText, setBodyText] = useState('');
  const [bodyError, setBodyError] = useState<string | null>(null);

  const [isExecuting, setIsExecuting] = useState(false);
  const [response, setResponse] = useState<PlaygroundResponse | null>(null);
  const [execError, setExecError] = useState<string | null>(null);
  const [copiedCurl, setCopiedCurl] = useState(false);
  const [copiedResp, setCopiedResp] = useState(false);
  const [showHeaders, setShowHeaders] = useState(false);

  const loadSchema = useCallback(async () => {
    setSchemaLoading(true);
    setSchemaError(null);
    try {
      const res = await fetch(apiUrl('/openapi.json'), {
        headers: { Accept: 'application/json' },
        cache: 'no-store',
      });
      if (!res.ok) {
        throw new Error(`Failed to load /openapi.json (HTTP ${res.status}).`);
      }
      const doc = (await res.json()) as OpenApiDocument;
      const parsed = parseOpenApiEndpoints(doc);
      setSchemaDoc(doc);
      setEndpoints(parsed);
      setSelectedId((prev) => prev ?? parsed[0]?.id ?? null);
    } catch (err) {
      setSchemaError(err instanceof Error ? err.message : 'Unable to load OpenAPI schema.');
    } finally {
      setSchemaLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadSchema();
  }, [loadSchema]);

  const selectedEndpoint = useMemo(
    () => endpoints.find((ep) => ep.id === selectedId) ?? null,
    [endpoints, selectedId],
  );

  const resetInputsForEndpoint = useCallback(
    (ep: ParsedEndpoint | null, doc: OpenApiDocument | null) => {
      setPathValues({});
      setQueryValues({});
      const initialHeaders: Record<string, string> = {};
      if (ep) {
        for (const h of ep.headerParams) {
          initialHeaders[h.name] = '';
        }
      }
      setHeaderValues(initialHeaders);
      setBodyError(null);
      setExecError(null);
      setResponse(null);
      if (ep?.requestSchema && doc) {
        const sample = buildSampleFromSchema(ep.requestSchema, doc);
        setBodyText(sample !== undefined ? JSON.stringify(sample, null, 2) : '{}');
      } else {
        setBodyText('');
      }
    },
    [],
  );

  useEffect(() => {
    resetInputsForEndpoint(selectedEndpoint, schemaDoc);
  }, [selectedEndpoint, schemaDoc, resetInputsForEndpoint]);

  const filteredEndpoints = useMemo(() => {
    const q = search.trim().toLowerCase();
    if (!q) {
      return endpoints;
    }
    return endpoints.filter(
      (ep) =>
        ep.path.toLowerCase().includes(q) ||
        ep.method.toLowerCase().includes(q) ||
        ep.summary.toLowerCase().includes(q) ||
        ep.tag.toLowerCase().includes(q),
    );
  }, [endpoints, search]);

  const groupedEndpoints = useMemo(() => {
    const map = new Map<string, ParsedEndpoint[]>();
    for (const ep of filteredEndpoints) {
      const list = map.get(ep.tag) ?? [];
      list.push(ep);
      map.set(ep.tag, list);
    }
    return Array.from(map.entries());
  }, [filteredEndpoints]);

  const resolvedUrl = selectedEndpoint ? buildResolvedUrl(selectedEndpoint, pathValues, queryValues) : '';
  const curlSnippet = selectedEndpoint
    ? buildSafeCurlCommand(selectedEndpoint, resolvedUrl, headerValues, bodyText)
    : '';

  const handleExecute = async () => {
    if (!selectedEndpoint) {
      return;
    }
    setBodyError(null);
    setExecError(null);
    setResponse(null);

    // Ensure required path params are filled
    const missingPath = selectedEndpoint.pathParams.filter((p) => !pathValues[p.name]?.trim());
    if (missingPath.length > 0) {
      setExecError(`Missing required path parameter(s): ${missingPath.map((p) => p.name).join(', ')}`);
      return;
    }

    const requestHeaders: Record<string, string> = {
      Accept: selectedEndpoint.isSse ? 'text/event-stream' : 'application/json',
    };
    for (const [name, value] of Object.entries(headerValues)) {
      if (value.trim()) {
        requestHeaders[name] = value.trim();
      }
    }
    if (token) {
      requestHeaders.Authorization = `Bearer ${token}`;
    }

    const init: RequestInit = {
      method: selectedEndpoint.method,
      headers: requestHeaders,
      cache: 'no-store',
    };

    if (selectedEndpoint.method !== 'GET' && selectedEndpoint.method !== 'DELETE' && bodyText.trim()) {
      try {
        const parsed = JSON.parse(bodyText);
        requestHeaders['Content-Type'] = 'application/json';
        init.body = JSON.stringify(parsed);
      } catch {
        setBodyError('Request body must be valid JSON.');
        return;
      }
    }

    setIsExecuting(true);
    const start = performance.now();
    try {
      const controller = new AbortController();
      const timeoutId = window.setTimeout(() => controller.abort(), selectedEndpoint.isSse ? 4000 : 12000);
      let res: Response;
      try {
        res = await fetch(apiUrl(resolvedUrl), { ...init, signal: controller.signal });
      } finally {
        window.clearTimeout(timeoutId);
      }

      const durationMs = Math.round(performance.now() - start);
      const resHeaders: Array<[string, string]> = [];
      res.headers.forEach((value, key) => resHeaders.push([key, value]));

      if (res.status === 401 && token) {
        handleUnauthorized();
      }

      let rawText = '';
      if (selectedEndpoint.isSse && res.body) {
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        try {
          const { value } = await reader.read();
          rawText = value ? decoder.decode(value) : '';
        } finally {
          await reader.cancel().catch(() => {});
        }
      } else {
        rawText = await res.text();
      }

      let formatted = rawText;
      let isJson = false;
      if (rawText.trim()) {
        try {
          formatted = JSON.stringify(JSON.parse(rawText), null, 2);
          isJson = true;
        } catch {
          isJson = false;
        }
      }

      setResponse({
        status: res.status,
        statusText: res.statusText || (res.ok ? 'OK' : 'Error'),
        durationMs,
        headers: resHeaders,
        bodyText: formatted,
        isJson,
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        setExecError(
          selectedEndpoint.isSse
            ? 'SSE snapshot check timed out after 4s.'
            : 'Request timed out after 12s.',
        );
      } else {
        setExecError(err instanceof Error ? err.message : 'Unable to reach backend API.');
      }
    } finally {
      setIsExecuting(false);
    }
  };

  const copyText = async (text: string, kind: 'curl' | 'resp') => {
    try {
      await navigator.clipboard.writeText(text);
      if (kind === 'curl') {
        setCopiedCurl(true);
        window.setTimeout(() => setCopiedCurl(false), 1800);
      } else {
        setCopiedResp(true);
        window.setTimeout(() => setCopiedResp(false), 1800);
      }
    } catch {
      // Clipboard API unavailable
    }
  };

  return (
    <div className="flex flex-col gap-6">
      {/* Header */}
      <div className="flex flex-col justify-between gap-3 rounded-lg border border-border bg-surface p-5 sm:flex-row sm:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Play className="h-4 w-4 text-primary" aria-hidden="true" />
            <h1 className="text-xl font-bold tracking-tight text-foreground">Interactive API Playground</h1>
            <Badge variant={isAuthenticated ? 'healthy' : 'neutral'}>
              <KeyRound className="h-3 w-3" aria-hidden="true" />
              {isAuthenticated && user ? `Signed in (${user.role})` : 'Unauthenticated'}
            </Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Explore and execute real endpoints parsed directly from <code className="font-mono">/openapi.json</code>.
            Authenticated requests attach your in-memory Bearer token automatically.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void loadSchema()} disabled={schemaLoading}>
          <RefreshCw className={`h-3.5 w-3.5 ${schemaLoading ? 'animate-spin' : ''}`} aria-hidden="true" />
          <span>Reload schema</span>
        </Button>
      </div>

      {schemaError && (
        <div
          role="alert"
          className="rounded-lg border border-warning/30 bg-warning-subtle px-4 py-3 text-sm text-warning"
        >
          {schemaError} Ensure the FastAPI backend is running and click <strong>Reload schema</strong>.
        </div>
      )}

      {schemaLoading ? (
        <Card role="status" aria-live="polite" aria-busy="true">
          <CardContent className="flex items-center gap-3 py-10">
            <span
              aria-hidden="true"
              className="h-4 w-4 animate-spin rounded-full border-2 border-border border-t-primary"
            />
            <span className="text-sm text-muted-foreground">Loading endpoints from /openapi.json…</span>
          </CardContent>
        </Card>
      ) : (
        <div className="grid grid-cols-1 gap-6 lg:grid-cols-[300px_minmax(0,1fr)]">
          {/* Endpoint Explorer */}
          <Card className="flex max-h-[760px] flex-col overflow-hidden">
            <div className="border-b border-border p-3">
              <div className="relative">
                <Search
                  className="pointer-events-none absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground"
                  aria-hidden="true"
                />
                <input
                  type="search"
                  aria-label="Filter endpoints"
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  placeholder="Filter by path, method, tag…"
                  className="flex h-9 w-full rounded-md border border-border bg-background pl-8 pr-3 text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                />
              </div>
              <p className="mt-2 text-[11px] text-muted-foreground">
                Showing {filteredEndpoints.length} of {endpoints.length} endpoints
              </p>
            </div>

            <nav aria-label="API endpoints" className="flex-1 overflow-y-auto p-2">
              {groupedEndpoints.length === 0 ? (
                <p className="px-3 py-6 text-center text-xs text-muted-foreground">No matching endpoints.</p>
              ) : (
                groupedEndpoints.map(([tag, items]) => (
                  <div key={tag} className="mb-3 last:mb-0">
                    <h2 className="px-2 py-1 text-[11px] font-semibold uppercase tracking-wider text-muted-foreground">
                      {tag}
                    </h2>
                    <ul className="space-y-0.5" role="list">
                      {items.map((ep) => {
                        const isActive = ep.id === selectedId;
                        return (
                          <li key={ep.id}>
                            <button
                              type="button"
                              onClick={() => setSelectedId(ep.id)}
                              aria-current={isActive ? 'true' : undefined}
                              className={`flex w-full items-start gap-2 rounded-md px-2 py-2 text-left transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                                isActive ? 'bg-primary-subtle' : 'hover:bg-surface-muted'
                              }`}
                            >
                              <span
                                className={`mt-0.5 inline-flex w-11 shrink-0 justify-center rounded border px-1 py-0.5 font-mono text-[10px] font-semibold ${
                                  METHOD_STYLES[ep.method] ?? 'border-border bg-surface-muted text-foreground'
                                }`}
                              >
                                {ep.method}
                              </span>
                              <span className="min-w-0 flex-1">
                                <span className="block break-all font-mono text-[11px] font-medium text-foreground">
                                  {ep.path}
                                </span>
                                <span className="block truncate text-[11px] text-muted-foreground">{ep.summary}</span>
                              </span>
                              {ep.requiresAuth && (
                                <Lock
                                  className="mt-1 h-3 w-3 shrink-0 text-muted-foreground"
                                  aria-label="Authentication required"
                                />
                              )}
                            </button>
                          </li>
                        );
                      })}
                    </ul>
                  </div>
                ))
              )}
            </nav>
          </Card>

          {/* Request Builder + Response Inspector */}
          <div className="flex min-w-0 flex-col gap-5">
            {!selectedEndpoint ? (
              <Card>
                <CardContent className="py-12 text-center text-sm text-muted-foreground">
                  Select an endpoint from the explorer to inspect and execute requests.
                </CardContent>
              </Card>
            ) : (
              <>
                <Card>
                  <CardHeader className="space-y-2 border-b border-border pb-4">
                    <div className="flex flex-wrap items-center gap-2">
                      <span
                        className={`inline-flex rounded border px-2 py-0.5 font-mono text-xs font-semibold ${
                          METHOD_STYLES[selectedEndpoint.method] ?? 'border-border bg-surface-muted'
                        }`}
                      >
                        {selectedEndpoint.method}
                      </span>
                      <code className="break-all font-mono text-sm font-semibold text-foreground">
                        {selectedEndpoint.path}
                      </code>
                      <Badge variant={selectedEndpoint.requiresAuth ? 'warning' : 'healthy'}>
                        {selectedEndpoint.requiresAuth ? 'Auth required' : 'Public'}
                      </Badge>
                    </div>
                    <CardTitle className="text-base">{selectedEndpoint.summary}</CardTitle>
                    {selectedEndpoint.description && (
                      <CardDescription className="text-xs">{selectedEndpoint.description}</CardDescription>
                    )}
                    {selectedEndpoint.requiresAuth && !isAuthenticated && (
                      <p className="rounded border border-warning/30 bg-warning-subtle px-3 py-2 text-xs text-warning">
                        This endpoint expects authentication. Use the <strong>Sign in</strong> button in the header to
                        attach a Bearer token in memory.
                      </p>
                    )}
                    {selectedEndpoint.isSse && (
                      <p className="rounded border border-border bg-surface-muted px-3 py-2 text-xs text-muted-foreground">
                        SSE endpoint: Execute reads the initial event snapshot and cancels cleanly. Full live streaming
                        viewer arrives in Phase 4.3.
                      </p>
                    )}
                  </CardHeader>

                  <CardContent className="space-y-5 pt-5">
                    {/* Path params */}
                    {selectedEndpoint.pathParams.length > 0 && (
                      <div className="space-y-2">
                        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                          Path Parameters
                        </h3>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          {selectedEndpoint.pathParams.map((p) => (
                            <div key={p.name} className="space-y-1">
                              <label htmlFor={`path-${p.name}`} className="text-xs font-medium text-foreground">
                                {p.name} <span className="text-primary">*</span>
                              </label>
                              <input
                                id={`path-${p.name}`}
                                type="text"
                                value={pathValues[p.name] ?? ''}
                                onChange={(e) => setPathValues((prev) => ({ ...prev, [p.name]: e.target.value }))}
                                placeholder={p.description ?? p.name}
                                className={INPUT_CLASS}
                              />
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {/* Query params */}
                    {selectedEndpoint.queryParams.length > 0 && (
                      <div className="space-y-2">
                        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                          Query Parameters
                        </h3>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          {selectedEndpoint.queryParams.map((p) => (
                            <div key={p.name} className="space-y-1">
                              <label htmlFor={`query-${p.name}`} className="text-xs font-medium text-foreground">
                                {p.name}
                                {p.required && <span className="ml-1 text-primary">*</span>}
                              </label>
                              <input
                                id={`query-${p.name}`}
                                type="text"
                                value={queryValues[p.name] ?? ''}
                                onChange={(e) => setQueryValues((prev) => ({ ...prev, [p.name]: e.target.value }))}
                                placeholder={p.description ?? p.name}
                                className={INPUT_CLASS}
                              />
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {/* Headers */}
                    {selectedEndpoint.headerParams.length > 0 && (
                      <div className="space-y-2">
                        <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">Headers</h3>
                        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                          {selectedEndpoint.headerParams.map((p) => (
                            <div key={p.name} className="space-y-1">
                              <div className="flex items-center justify-between gap-2">
                                <label htmlFor={`header-${p.name}`} className="text-xs font-medium text-foreground">
                                  {p.name}
                                  {p.required && <span className="ml-1 text-primary">*</span>}
                                </label>
                                {p.name.toLowerCase() === 'idempotency-key' && (
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setHeaderValues((prev) => ({
                                        ...prev,
                                        [p.name]: `idem-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
                                      }))
                                    }
                                    className="inline-flex items-center gap-1 text-[11px] font-medium text-primary hover:underline"
                                  >
                                    <Sparkles className="h-3 w-3" aria-hidden="true" />
                                    Generate
                                  </button>
                                )}
                              </div>
                              <input
                                id={`header-${p.name}`}
                                type="text"
                                value={headerValues[p.name] ?? ''}
                                onChange={(e) => setHeaderValues((prev) => ({ ...prev, [p.name]: e.target.value }))}
                                placeholder={p.description ?? p.name}
                                className={INPUT_CLASS}
                              />
                            </div>
                          ))}
                        </div>
                      </div>
                    )}

                    {/* JSON Body */}
                    {selectedEndpoint.method !== 'GET' && selectedEndpoint.method !== 'DELETE' && (
                      <div className="space-y-2">
                        <div className="flex items-center justify-between gap-2">
                          <label htmlFor="playground-json-body" className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                            JSON Request Body
                          </label>
                          <button
                            type="button"
                            onClick={() => {
                              try {
                                setBodyText(JSON.stringify(JSON.parse(bodyText), null, 2));
                                setBodyError(null);
                              } catch {
                                setBodyError('Cannot format invalid JSON.');
                              }
                            }}
                            className="text-[11px] font-medium text-primary hover:underline"
                          >
                            Format JSON
                          </button>
                        </div>
                        <textarea
                          id="playground-json-body"
                          rows={8}
                          spellCheck={false}
                          value={bodyText}
                          onChange={(e) => {
                            setBodyText(e.target.value);
                            setBodyError(null);
                          }}
                          className="w-full rounded-md border border-border bg-background p-3 font-mono text-xs leading-relaxed text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        />
                        {bodyError && (
                          <p role="alert" className="text-xs font-medium text-primary">
                            {bodyError}
                          </p>
                        )}
                      </div>
                    )}

                    {/* Actions */}
                    <div className="flex flex-wrap items-center gap-2 border-t border-border pt-4">
                      <Button onClick={() => void handleExecute()} disabled={isExecuting}>
                        <Play className="h-4 w-4" aria-hidden="true" />
                        <span>{isExecuting ? 'Executing…' : 'Execute'}</span>
                      </Button>
                      <Button variant="outline" size="sm" onClick={() => void copyText(curlSnippet, 'curl')}>
                        {copiedCurl ? (
                          <Check className="h-3.5 w-3.5 text-healthy" aria-hidden="true" />
                        ) : (
                          <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                        )}
                        <span>{copiedCurl ? 'Copied cURL' : 'Copy as cURL'}</span>
                      </Button>
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() => resetInputsForEndpoint(selectedEndpoint, schemaDoc)}
                      >
                        <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>Reset</span>
                      </Button>
                      <code className="ml-auto hidden truncate rounded bg-surface-muted px-2 py-1 font-mono text-[11px] text-muted-foreground xl:block">
                        {resolvedUrl}
                      </code>
                    </div>
                  </CardContent>
                </Card>

                {/* Response Inspector */}
                <Card>
                  <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 pb-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <CardTitle className="text-sm">Response</CardTitle>
                      {response && (
                        <>
                          <Badge variant={getStatusBadgeVariant(response.status)}>
                            {response.status} {response.statusText}
                          </Badge>
                          <span className="font-mono text-xs text-muted-foreground">{response.durationMs} ms</span>
                        </>
                      )}
                    </div>
                    {response && (
                      <div className="flex items-center gap-2">
                        <Button variant="ghost" size="sm" onClick={() => setShowHeaders((prev) => !prev)}>
                          {showHeaders ? 'Hide headers' : `Headers (${response.headers.length})`}
                        </Button>
                        <Button variant="outline" size="sm" onClick={() => void copyText(response.bodyText, 'resp')}>
                          {copiedResp ? (
                            <Check className="h-3.5 w-3.5 text-healthy" aria-hidden="true" />
                          ) : (
                            <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                          )}
                          <span>{copiedResp ? 'Copied' : 'Copy response'}</span>
                        </Button>
                      </div>
                    )}
                  </CardHeader>
                  <CardContent className="space-y-3">
                    {execError && (
                      <div
                        role="alert"
                        className="rounded-md border border-primary/30 bg-primary-subtle px-3 py-2.5 text-xs font-medium text-primary"
                      >
                        {execError}
                      </div>
                    )}

                    {!response && !execError && (
                      <p className="rounded-md border border-dashed border-border py-8 text-center text-xs text-muted-foreground">
                        Click <strong>Execute</strong> to send a live request to{' '}
                        <code className="font-mono text-foreground">{resolvedUrl}</code>.
                      </p>
                    )}

                    {response && (
                      <>
                        {getStatusHint(response.status) && (
                          <p className="rounded-md border border-warning/30 bg-warning-subtle px-3 py-2 text-xs text-warning">
                            {getStatusHint(response.status)}
                          </p>
                        )}
                        {showHeaders && (
                          <div className="max-h-40 overflow-y-auto rounded-md border border-border bg-background p-3 font-mono text-[11px] text-muted-foreground">
                            {response.headers.map(([k, v]) => (
                              <div key={k} className="break-all">
                                <span className="font-semibold text-foreground">{k}:</span> {v}
                              </div>
                            ))}
                          </div>
                        )}
                        <pre className="max-h-[420px] overflow-auto rounded-md border border-border bg-background p-4 font-mono text-xs leading-relaxed text-foreground">
                          <code>{response.bodyText || '(empty response body)'}</code>
                        </pre>
                      </>
                    )}
                  </CardContent>
                </Card>
              </>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
