import {
  AlertTriangle,
  Bot,
  ChevronDown,
  ChevronRight,
  RotateCcw,
  Send,
  Trash2,
  User,
  Wrench,
} from 'lucide-react';
import { useEffect, useRef, useState, type KeyboardEvent } from 'react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { useAuth } from '@/context/AuthContext';
import { ApiClientError } from '@/lib/apiClient';
import type { SupportAskResponse, SupportHistoryMessage } from '@/types/support';

const SUGGESTED_QUESTIONS = [
  'Where is my order right now?',
  'Why is my order delayed?',
  'Has a rider been assigned yet?',
  'What is my payment status and current ETA?',
] as const;

const MAX_HISTORY_TURNS = 8;

interface ChatMessage {
  id: string;
  role: 'user' | 'assistant';
  content: string;
  timestamp: string;
  response?: SupportAskResponse;
  durationMs?: number;
  error?: string;
  retryQuestion?: string;
}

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

function buildHistory(messages: ChatMessage[]): SupportHistoryMessage[] {
  return messages
    .filter((m) => !m.error && m.content.trim().length > 0)
    .slice(-MAX_HISTORY_TURNS)
    .map((m) => ({
      role: m.role,
      content: m.content.trim().slice(0, 1000),
    }));
}

export function SupportPage() {
  const { isAuthenticated, user, authorizedFetch } = useAuth();
  const [orderId, setOrderId] = useState('');
  const [input, setInput] = useState('');
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [expandedToolsByMsg, setExpandedToolsByMsg] = useState<Record<string, boolean>>({});
  const scrollEndRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    scrollEndRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [messages, isLoading]);

  const sendMessage = async (rawQuestion: string, appendUserBubble = true) => {
    setValidationError(null);
    const trimmedOrderId = orderId.trim();
    const trimmedQuestion = rawQuestion.trim();

    if (!isAuthenticated) {
      setValidationError('Sign in first using the header button so a Bearer token can be attached.');
      return;
    }
    if (!trimmedOrderId) {
      setValidationError('Enter an existing Order ID before starting the chat.');
      return;
    }
    if (!trimmedQuestion) {
      return;
    }

    const history = buildHistory(messages);
    const userMsg: ChatMessage = {
      id: `u-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
      role: 'user',
      content: trimmedQuestion,
      timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
    };

    if (appendUserBubble) {
      setMessages((prev) => [...prev, userMsg]);
      setInput('');
    }
    setIsLoading(true);
    const start = performance.now();

    try {
      const data = await authorizedFetch<SupportAskResponse>('/api/support/ask', {
        method: 'POST',
        body: JSON.stringify({
          order_id: trimmedOrderId,
          question: trimmedQuestion,
          history,
        }),
      });
      const durationMs = Math.round(performance.now() - start);
      const assistantMsg: ChatMessage = {
        id: `a-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
        role: 'assistant',
        content: data.answer,
        timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
        response: data,
        durationMs,
      };
      setMessages((prev) => [...prev, assistantMsg]);
    } catch (err) {
      const durationMs = Math.round(performance.now() - start);
      const message =
        err instanceof ApiClientError
          ? `${err.code}: ${err.message}`
          : err instanceof Error
            ? err.message
            : 'Unable to reach /api/support/ask.';
      const errMsg: ChatMessage = {
        id: `e-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
        role: 'assistant',
        content: message,
        timestamp: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
        durationMs,
        error: message,
        retryQuestion: trimmedQuestion,
      };
      setMessages((prev) => [...prev, errMsg]);
    } finally {
      setIsLoading(false);
    }
  };

  const handleKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      if (!isLoading) {
        void sendMessage(input);
      }
    }
  };

  const handleClear = () => {
    setMessages([]);
    setExpandedToolsByMsg({});
    setValidationError(null);
  };

  const toggleTools = (msgId: string) => {
    setExpandedToolsByMsg((prev) => ({ ...prev, [msgId]: !prev[msgId] }));
  };

  return (
    <div className="flex flex-col gap-4">
      {/* Header */}
      <div className="flex flex-col justify-between gap-3 rounded-lg border border-border bg-surface p-5 sm:flex-row sm:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Bot className="h-4 w-4 text-primary" aria-hidden="true" />
            <h1 className="text-xl font-bold tracking-tight text-foreground">Support AI</h1>
            <Badge variant={isAuthenticated ? 'healthy' : 'neutral'}>
              {isAuthenticated && user ? `Signed in (${user.role})` : 'Auth required'}
            </Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Multi-turn conversational support powered by Groq tool-calling when configured, with explicit deterministic
            fallback. Answers are grounded strictly in live order records.
          </p>
        </div>
        {messages.length > 0 && (
          <Button variant="outline" size="sm" onClick={handleClear} disabled={isLoading}>
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Clear chat</span>
          </Button>
        )}
      </div>

      {/* Order ID Bar */}
      <div className="flex flex-col gap-2 rounded-lg border border-border bg-surface px-4 py-3 sm:flex-row sm:items-center">
        <label htmlFor="support-order-id" className="shrink-0 text-xs font-semibold text-foreground">
          Order ID
        </label>
        <input
          id="support-order-id"
          type="text"
          value={orderId}
          onChange={(e) => {
            setOrderId(e.target.value);
            if (validationError) {
              setValidationError(null);
            }
          }}
          placeholder="Paste an existing Order ID to chat about…"
          className="flex h-9 w-full rounded-md border border-border bg-background px-3 font-mono text-xs text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        />
      </div>

      {validationError && (
        <div
          role="alert"
          className="rounded-md border border-primary/30 bg-primary-subtle px-3 py-2 text-xs font-medium text-primary"
        >
          {validationError}
        </div>
      )}

      {/* Chat Thread */}
      <Card className="flex min-h-[420px] flex-col overflow-hidden">
        <div className="flex-1 space-y-4 overflow-y-auto p-4 sm:p-5">
          {messages.length === 0 && !isLoading && (
            <div className="flex h-full min-h-[260px] flex-col items-center justify-center gap-4 text-center">
              <div className="flex h-12 w-12 items-center justify-center rounded-full border border-border bg-surface-muted">
                <Bot className="h-6 w-6 text-primary" aria-hidden="true" />
              </div>
              <div className="max-w-md space-y-1">
                <p className="text-sm font-semibold text-foreground">Ask anything about your order</p>
                <p className="text-xs text-muted-foreground">
                  Enter an Order ID above and type a question below. The assistant dynamically fetches fresh order,
                  dispatch, and location evidence before answering.
                </p>
              </div>
              <div className="flex max-w-lg flex-wrap justify-center gap-2">
                {SUGGESTED_QUESTIONS.map((q) => (
                  <button
                    key={q}
                    type="button"
                    onClick={() => void sendMessage(q)}
                    className="rounded-full border border-border bg-surface-muted px-3 py-1.5 text-xs font-medium text-foreground transition-colors hover:border-primary/50 hover:bg-primary-subtle hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    {q}
                  </button>
                ))}
              </div>
            </div>
          )}

          {messages.map((msg) => {
            const isUser = msg.role === 'user';
            const toolsOpen = Boolean(expandedToolsByMsg[msg.id]);
            const resp = msg.response;
            const isFallback = Boolean(resp?.fallback_used || resp?.provider === 'deterministic');

            return (
              <div
                key={msg.id}
                className={`flex gap-3 ${isUser ? 'flex-row-reverse' : 'flex-row'}`}
              >
                <div
                  className={`flex h-7 w-7 shrink-0 items-center justify-center rounded-full border ${
                    isUser
                      ? 'border-primary/30 bg-primary-subtle text-primary'
                      : 'border-border bg-surface-muted text-foreground'
                  }`}
                  aria-hidden="true"
                >
                  {isUser ? <User className="h-3.5 w-3.5" /> : <Bot className="h-3.5 w-3.5" />}
                </div>

                <div className={`flex max-w-[85%] flex-col gap-1.5 ${isUser ? 'items-end' : 'items-start'}`}>
                  <div
                    className={`rounded-2xl px-4 py-2.5 text-sm leading-relaxed ${
                      isUser
                        ? 'rounded-tr-sm bg-primary text-primary-foreground'
                        : msg.error
                          ? 'rounded-tl-sm border border-primary/40 bg-primary-subtle text-primary'
                          : 'rounded-tl-sm border border-border bg-surface-muted text-foreground'
                    }`}
                  >
                    <p className="whitespace-pre-wrap break-words">{msg.content}</p>
                    {msg.error && msg.retryQuestion && (
                      <Button
                        variant="outline"
                        size="sm"
                        className="mt-2"
                        disabled={isLoading}
                        onClick={() => void sendMessage(msg.retryQuestion!, false)}
                      >
                        <RotateCcw className="h-3 w-3" aria-hidden="true" />
                        <span>Retry</span>
                      </Button>
                    )}
                  </div>

                  {/* Metadata row for assistant responses */}
                  {resp && (
                    <div className="flex flex-wrap items-center gap-1.5 px-1">
                      <Badge variant={isFallback ? 'warning' : 'healthy'}>
                        {isFallback
                          ? 'Deterministic fallback'
                          : `${resp.provider ?? 'groq'}${resp.model ? ` · ${resp.model}` : ''}`}
                      </Badge>
                      {resp.fallback_reason && (
                        <span className="font-mono text-[10px] text-warning">{resp.fallback_reason}</span>
                      )}
                      <Badge variant={severityVariant(resp.delay_classification.severity)}>
                        {resp.delay_classification.primary_reason}
                      </Badge>
                      {resp.tool_calls.length > 0 && (
                        <button
                          type="button"
                          onClick={() => toggleTools(msg.id)}
                          aria-expanded={toolsOpen}
                          className="inline-flex items-center gap-1 rounded border border-border bg-background px-2 py-0.5 font-mono text-[10px] font-medium text-muted-foreground hover:border-primary/40 hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                        >
                          <Wrench className="h-2.5 w-2.5" aria-hidden="true" />
                          <span>{resp.tool_calls.length} tool(s)</span>
                          {toolsOpen ? (
                            <ChevronDown className="h-2.5 w-2.5" aria-hidden="true" />
                          ) : (
                            <ChevronRight className="h-2.5 w-2.5" aria-hidden="true" />
                          )}
                        </button>
                      )}
                      <span className="font-mono text-[10px] text-muted-foreground">
                        {msg.timestamp}
                        {msg.durationMs !== undefined ? ` · ${msg.durationMs}ms` : ''}
                      </span>
                    </div>
                  )}

                  {resp && isFallback && (
                    <div className="flex items-center gap-1.5 px-1 text-[11px] text-warning">
                      <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
                      <span>
                        Not AI-generated: configure <code className="font-mono">LLM_PROVIDER=groq</code> and{' '}
                        <code className="font-mono">LLM_API_KEY</code> on the backend for live AI responses.
                      </span>
                    </div>
                  )}

                  {/* Collapsible tool call inspector */}
                  {resp && toolsOpen && (
                    <div className="mt-1 w-full max-w-2xl space-y-2 rounded-lg border border-border bg-background p-3">
                      {resp.tool_calls.map((tc, idx) => (
                        <div key={`${tc.tool}-${idx}`} className="space-y-1 rounded border border-border bg-surface p-2.5">
                          <p className="font-mono text-[11px] font-semibold text-foreground">{tc.tool}</p>
                          <pre className="max-h-40 overflow-auto rounded bg-background p-2 font-mono text-[10px] text-muted-foreground">
                            <code>{JSON.stringify({ arguments: tc.arguments, result: tc.result }, null, 2)}</code>
                          </pre>
                        </div>
                      ))}
                    </div>
                  )}

                  {isUser && (
                    <span className="px-1 font-mono text-[10px] text-muted-foreground">{msg.timestamp}</span>
                  )}
                </div>
              </div>
            );
          })}

          {isLoading && (
            <div className="flex items-center gap-3" role="status" aria-live="polite">
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full border border-border bg-surface-muted">
                <Bot className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
              </div>
              <div className="flex items-center gap-1.5 rounded-2xl rounded-tl-sm border border-border bg-surface-muted px-4 py-3 text-xs text-muted-foreground">
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-primary" />
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-primary [animation-delay:150ms]" />
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-primary [animation-delay:300ms]" />
                <span className="ml-1">Checking order data…</span>
              </div>
            </div>
          )}

          <div ref={scrollEndRef} />
        </div>

        {/* Input Bar */}
        <div className="border-t border-border bg-surface p-3 sm:p-4">
          <div className="flex items-end gap-2">
            <textarea
              rows={2}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="Type a message… (Enter to send, Shift+Enter for new line)"
              aria-label="Support chat message"
              className="flex-1 resize-none rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
            <Button
              type="button"
              onClick={() => void sendMessage(input)}
              disabled={isLoading || !input.trim()}
              aria-label="Send message"
              className="h-10 shrink-0 px-4"
            >
              <Send className="h-4 w-4" aria-hidden="true" />
              <span className="hidden sm:inline">Send</span>
            </Button>
          </div>
        </div>
      </Card>
    </div>
  );
}
