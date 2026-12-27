import {
  Bot,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  RotateCcw,
  Send,
  Wrench,
} from 'lucide-react';
import { useState, type FormEvent } from 'react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { useAuth } from '@/context/AuthContext';
import { ApiClientError } from '@/lib/apiClient';
import type { SupportAskResponse } from '@/types/support';

const EXAMPLE_QUESTIONS = [
  'Where is my order?',
  'Why is my order late?',
  'Has a rider been assigned yet?',
  'What is the current payment and ETA status?',
] as const;

function severityVariant(severity: string): 'neutral' | 'healthy' | 'warning' | 'primary' {
  switch (severity) {
    case 'none':
      return 'healthy';
    case 'low':
      return 'neutral';
    case 'medium':
      return 'warning';
    case 'high':
      return 'primary';
    default:
      return 'neutral';
  }
}

export function SupportPage() {
  const { isAuthenticated, user, authorizedFetch } = useAuth();
  const [orderId, setOrderId] = useState('');
  const [question, setQuestion] = useState<string>(EXAMPLE_QUESTIONS[0]);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [httpStatus, setHttpStatus] = useState<number | null>(null);
  const [durationMs, setDurationMs] = useState<number | null>(null);
  const [result, setResult] = useState<SupportAskResponse | null>(null);
  const [expandedTools, setExpandedTools] = useState<Set<number>>(() => new Set());
  const [showRawJson, setShowRawJson] = useState(false);
  const [copiedRaw, setCopiedRaw] = useState(false);

  const handleSubmit = async (event: FormEvent) => {
    event.preventDefault();
    setError(null);
    setResult(null);
    setHttpStatus(null);
    setDurationMs(null);
    setExpandedTools(new Set());

    const trimmedOrderId = orderId.trim();
    const trimmedQuestion = question.trim();
    if (!trimmedOrderId) {
      setError('Enter an existing Order ID.');
      return;
    }
    if (!trimmedQuestion) {
      setError('Enter a support question.');
      return;
    }
    if (!isAuthenticated) {
      setError('Sign in first using the header button so a Bearer token can be attached.');
      return;
    }

    setIsLoading(true);
    const start = performance.now();
    try {
      const data = await authorizedFetch<SupportAskResponse>('/api/support/ask', {
        method: 'POST',
        body: JSON.stringify({ order_id: trimmedOrderId, question: trimmedQuestion }),
      });
      setDurationMs(Math.round(performance.now() - start));
      setHttpStatus(200);
      setResult(data);
    } catch (err) {
      setDurationMs(Math.round(performance.now() - start));
      if (err instanceof ApiClientError) {
        setHttpStatus(err.status || null);
        setError(`${err.code}: ${err.message}`);
      } else {
        setError(err instanceof Error ? err.message : 'Unable to reach /api/support/ask.');
      }
    } finally {
      setIsLoading(false);
    }
  };

  const handleClear = () => {
    setResult(null);
    setError(null);
    setHttpStatus(null);
    setDurationMs(null);
    setExpandedTools(new Set());
    setShowRawJson(false);
  };

  const toggleTool = (index: number) => {
    setExpandedTools((prev) => {
      const next = new Set(prev);
      if (next.has(index)) {
        next.delete(index);
      } else {
        next.add(index);
      }
      return next;
    });
  };

  const copyRawJson = async () => {
    if (!result) {
      return;
    }
    try {
      await navigator.clipboard.writeText(JSON.stringify(result, null, 2));
      setCopiedRaw(true);
      window.setTimeout(() => setCopiedRaw(false), 1800);
    } catch {
      // Clipboard unavailable
    }
  };

  return (
    <div className="flex flex-col gap-6">
      {/* Header */}
      <div className="flex flex-col justify-between gap-3 rounded-lg border border-border bg-surface p-5 sm:flex-row sm:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Bot className="h-4 w-4 text-primary" aria-hidden="true" />
            <h1 className="text-xl font-bold tracking-tight text-foreground">Support AI Inspector</h1>
            <Badge variant={isAuthenticated ? 'healthy' : 'neutral'}>
              {isAuthenticated && user ? `Signed in (${user.role})` : 'Auth required'}
            </Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Queries <code className="font-mono">POST /api/support/ask</code> (stateless, single-turn) and inspects the
            grounded answer, delay classification, and deterministic backend tool calls.
          </p>
        </div>
        {(result || error) && (
          <Button variant="outline" size="sm" onClick={handleClear}>
            <RotateCcw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Clear response</span>
          </Button>
        )}
      </div>

      {!isAuthenticated && (
        <div
          role="status"
          className="rounded-lg border border-warning/30 bg-warning-subtle px-4 py-3 text-xs text-warning"
        >
          Sign in with an authorized account (order customer, assigned rider, owning restaurant, or admin) using the{' '}
          <strong>Sign in</strong> button in the header to query <code className="font-mono">/api/support/ask</code>.
        </div>
      )}

      {/* Composer */}
      <Card>
        <CardHeader className="pb-3">
          <CardTitle className="text-sm">Ask Support</CardTitle>
          <CardDescription className="text-xs">
            Each request is independent — the backend does not persist multi-turn conversation history.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <label htmlFor="support-order-id" className="text-xs font-medium text-foreground">
                Order ID
              </label>
              <input
                id="support-order-id"
                type="text"
                value={orderId}
                onChange={(e) => setOrderId(e.target.value)}
                placeholder="Enter an existing order ID"
                className="flex h-10 w-full rounded-md border border-border bg-background px-3 py-2 font-mono text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
            </div>

            <div className="space-y-1.5">
              <label htmlFor="support-question" className="text-xs font-medium text-foreground">
                Question
              </label>
              <textarea
                id="support-question"
                rows={3}
                value={question}
                onChange={(e) => setQuestion(e.target.value)}
                placeholder="Ask where the order is or why it might be delayed…"
                className="w-full rounded-md border border-border bg-background p-3 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              />
              <div className="flex flex-wrap gap-1.5 pt-1">
                {EXAMPLE_QUESTIONS.map((ex) => (
                  <button
                    key={ex}
                    type="button"
                    onClick={() => setQuestion(ex)}
                    className="rounded-md border border-border bg-surface-muted px-2.5 py-1 text-[11px] font-medium text-muted-foreground transition-colors hover:border-primary/40 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {ex}
                  </button>
                ))}
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-3">
              <Button type="submit" disabled={isLoading}>
                <Send className="h-4 w-4" aria-hidden="true" />
                <span>{isLoading ? 'Querying…' : 'Send question'}</span>
              </Button>
              {httpStatus !== null && (
                <Badge variant={httpStatus >= 200 && httpStatus < 300 ? 'healthy' : 'primary'}>
                  HTTP {httpStatus}
                </Badge>
              )}
              {durationMs !== null && (
                <span className="font-mono text-xs text-muted-foreground">{durationMs} ms</span>
              )}
            </div>
          </form>

          {error && (
            <div
              role="alert"
              className="mt-4 rounded-md border border-primary/30 bg-primary-subtle px-3 py-2.5 text-xs font-medium text-primary"
            >
              {error}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Response & Tool-Call Inspector */}
      {!result && !error && !isLoading && (
        <Card>
          <CardContent className="py-10 text-center text-xs text-muted-foreground">
            Submit an order ID and question to inspect the grounded response, delay classification, and backend tool calls.
          </CardContent>
        </Card>
      )}

      {result && (
        <div className="flex flex-col gap-5">
          {/* Grounded Answer */}
          <Card>
            <CardHeader className="pb-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="text-sm">Assistant Response</CardTitle>
                <Badge variant={result.grounded ? 'healthy' : 'warning'}>
                  {result.grounded ? 'Grounded in tool data' : 'Ungrounded'}
                </Badge>
              </div>
              <CardDescription className="text-xs">
                Answer generated strictly from internal database and Redis tool results.
              </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
              <p className="rounded-md border border-border bg-background p-4 text-sm leading-relaxed text-foreground">
                {result.answer}
              </p>

              {/* Delay Classification */}
              <div className="rounded-md border border-border bg-surface-muted p-4">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                    Delay Classification
                  </span>
                  <Badge variant={result.delay_classification.is_delayed ? 'warning' : 'healthy'}>
                    {result.delay_classification.primary_reason}
                  </Badge>
                  <Badge variant={severityVariant(result.delay_classification.severity)}>
                    severity: {result.delay_classification.severity}
                  </Badge>
                  <span className="ml-auto font-mono text-[11px] text-muted-foreground">
                    elapsed: {result.delay_classification.elapsed_seconds}s
                  </span>
                </div>
                {result.delay_classification.reasons.length > 0 && (
                  <p className="mt-2 font-mono text-[11px] text-muted-foreground">
                    reasons: {result.delay_classification.reasons.join(', ')}
                  </p>
                )}
              </div>
            </CardContent>
          </Card>

          {/* Tool-Call Inspector */}
          <Card>
            <CardHeader className="border-b border-border pb-3">
              <div className="flex items-center gap-2">
                <Wrench className="h-4 w-4 text-primary" aria-hidden="true" />
                <CardTitle className="text-sm">Tool Calls ({result.tool_calls.length})</CardTitle>
              </div>
              <CardDescription className="text-xs">
                Actual tool names, arguments, and returned result payloads. The backend does not return a separate
                per-tool success boolean; inspect each payload directly.
              </CardDescription>
            </CardHeader>
            <CardContent className="pt-4">
              {result.tool_calls.length === 0 ? (
                <p className="text-xs text-muted-foreground">No tool calls were returned.</p>
              ) : (
                <ul className="space-y-2" role="list">
                  {result.tool_calls.map((tc, idx) => {
                    const isExpanded = expandedTools.has(idx);
                    return (
                      <li key={`${tc.tool}-${idx}`} className="rounded-md border border-border bg-background">
                        <button
                          type="button"
                          onClick={() => toggleTool(idx)}
                          aria-expanded={isExpanded}
                          className="flex w-full items-center gap-2.5 px-3 py-2.5 text-left hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          {isExpanded ? (
                            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                          ) : (
                            <ChevronRight className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                          )}
                          <code className="font-mono text-xs font-semibold text-foreground">{tc.tool}</code>
                          <Badge variant="neutral" className="ml-auto">
                            Result payload returned
                          </Badge>
                        </button>
                        {isExpanded && (
                          <div className="space-y-3 border-t border-border bg-surface p-3">
                            <div>
                              <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                                Arguments
                              </p>
                              <pre className="overflow-x-auto rounded border border-border bg-background p-2.5 font-mono text-[11px] text-foreground">
                                <code>{JSON.stringify(tc.arguments, null, 2)}</code>
                              </pre>
                            </div>
                            <div>
                              <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                                Returned Result
                              </p>
                              <pre className="max-h-72 overflow-auto rounded border border-border bg-background p-2.5 font-mono text-[11px] text-foreground">
                                <code>{JSON.stringify(tc.result, null, 2)}</code>
                              </pre>
                            </div>
                          </div>
                        )}
                      </li>
                    );
                  })}
                </ul>
              )}
            </CardContent>
          </Card>

          {/* Raw JSON Inspector */}
          <Card>
            <CardHeader className="flex flex-row items-center justify-between gap-2 pb-3">
              <CardTitle className="text-sm">Raw JSON Response</CardTitle>
              <div className="flex items-center gap-2">
                <Button variant="ghost" size="sm" onClick={() => setShowRawJson((prev) => !prev)}>
                  {showRawJson ? 'Hide JSON' : 'Show JSON'}
                </Button>
                <Button variant="outline" size="sm" onClick={() => void copyRawJson()}>
                  {copiedRaw ? (
                    <Check className="h-3.5 w-3.5 text-healthy" aria-hidden="true" />
                  ) : (
                    <Copy className="h-3.5 w-3.5" aria-hidden="true" />
                  )}
                  <span>{copiedRaw ? 'Copied' : 'Copy JSON'}</span>
                </Button>
              </div>
            </CardHeader>
            {showRawJson && (
              <CardContent>
                <pre className="max-h-96 overflow-auto rounded-md border border-border bg-background p-4 font-mono text-[11px] leading-relaxed text-foreground">
                  <code>{JSON.stringify(result, null, 2)}</code>
                </pre>
              </CardContent>
            )}
          </Card>
        </div>
      )}
    </div>
  );
}
