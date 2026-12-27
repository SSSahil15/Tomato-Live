import { AlertTriangle, ChevronDown, ChevronRight, RefreshCw } from 'lucide-react';
import { Fragment, useMemo, useState } from 'react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import type { SectionState } from '@/hooks/useOpsDashboard';
import type { OpsDelaysResponse } from '@/types/ops';

function formatElapsed(seconds: number): string {
  if (seconds < 60) {
    return `${seconds}s`;
  }
  const mins = Math.floor(seconds / 60);
  const secs = seconds % 60;
  if (mins < 60) {
    return `${mins}m ${secs}s`;
  }
  const hours = Math.floor(mins / 60);
  return `${hours}h ${mins % 60}m`;
}

function severityVariant(severity: string): 'neutral' | 'healthy' | 'warning' | 'primary' {
  switch (severity) {
    case 'high':
      return 'primary';
    case 'medium':
      return 'warning';
    case 'low':
      return 'neutral';
    default:
      return 'healthy';
  }
}

interface DelaysMonitorSectionProps {
  state: SectionState<OpsDelaysResponse>;
  limit: number;
  onLimitChange: (limit: number) => void;
  onRefresh: () => void;
}

export function DelaysMonitorSection({
  state,
  limit,
  onLimitChange,
  onRefresh,
}: DelaysMonitorSectionProps) {
  const { data, isLoading, errorStatus, errorMessage, lastUpdatedAt } = state;
  const [reasonFilter, setReasonFilter] = useState('ALL');
  const [severityFilter, setSeverityFilter] = useState('ALL');
  const [expandedOrderIds, setExpandedOrderIds] = useState<Set<string>>(() => new Set());

  const reasonCounts = useMemo(() => {
    const map = new Map<string, number>();
    for (const item of data?.orders ?? []) {
      const reason = item.delay_classification.primary_reason;
      map.set(reason, (map.get(reason) ?? 0) + 1);
    }
    return Array.from(map.entries()).sort((a, b) => b[1] - a[1]);
  }, [data]);

  const filteredOrders = useMemo(() => {
    const list = (data?.orders ?? []).filter((item) => {
      if (reasonFilter !== 'ALL' && item.delay_classification.primary_reason !== reasonFilter) {
        return false;
      }
      if (severityFilter !== 'ALL' && item.delay_classification.severity !== severityFilter) {
        return false;
      }
      return true;
    });
    return [...list].sort(
      (a, b) => b.delay_classification.elapsed_seconds - a.delay_classification.elapsed_seconds,
    );
  }, [data, reasonFilter, severityFilter]);

  const toggleExpand = (orderId: string) => {
    setExpandedOrderIds((prev) => {
      const next = new Set(prev);
      if (next.has(orderId)) {
        next.delete(orderId);
      } else {
        next.add(orderId);
      }
      return next;
    });
  };

  return (
    <Card id="ops-delays" aria-labelledby="delays-monitor-heading" className="scroll-mt-24">
      <CardHeader className="flex flex-col justify-between gap-3 border-b border-border pb-4 sm:flex-row sm:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <AlertTriangle className="h-4 w-4 text-primary" aria-hidden="true" />
            <CardTitle id="delays-monitor-heading" className="text-base">
              C. Delivery Delay Monitoring
            </CardTitle>
            {data && (
              <Badge variant={data.count > 0 ? 'warning' : 'healthy'}>
                {data.count} delayed
              </Badge>
            )}
          </div>
          <CardDescription className="text-xs">
            Direct snapshot from <code className="font-mono">GET /api/support/ops/delays</code> (bulk-loaded active
            orders with server-side delay classification).
          </CardDescription>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <select
            aria-label="Max active orders scanned"
            value={limit}
            onChange={(e) => onLimitChange(Number(e.target.value))}
            className="h-9 rounded-md border border-border bg-background px-2.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <option value={50}>Limit: 50</option>
            <option value={100}>Limit: 100</option>
            <option value={200}>Limit: 200</option>
            <option value={500}>Limit: 500</option>
          </select>
          <Button variant="outline" size="sm" onClick={onRefresh} disabled={isLoading}>
            <RefreshCw className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`} aria-hidden="true" />
            <span>{isLoading ? 'Refreshing…' : 'Refresh delays'}</span>
          </Button>
        </div>
      </CardHeader>

      <CardContent className="space-y-5 pt-5">
        {errorMessage && (
          <div
            role="alert"
            className="rounded-md border border-primary/30 bg-primary-subtle px-3 py-2.5 text-xs font-medium text-primary"
          >
            {errorStatus ? `[HTTP ${errorStatus}] ` : ''}
            {errorMessage}
            {lastUpdatedAt ? ' Showing previous snapshot.' : ''}
          </div>
        )}

        {!data && isLoading && (
          <p role="status" aria-live="polite" className="py-6 text-center text-xs text-muted-foreground">
            Loading delayed orders…
          </p>
        )}

        {data && data.orders.length === 0 && (
          <p className="rounded-md border border-dashed border-border py-8 text-center text-xs text-muted-foreground">
            No delayed active orders reported by <code className="font-mono">/api/support/ops/delays</code>.
          </p>
        )}

        {data && data.orders.length > 0 && (
          <>
            <div className="space-y-2.5">
              <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                Distribution by Primary Reason
              </p>
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {reasonCounts.map(([reason, count]) => {
                  const pct = Math.round((count / data.orders.length) * 100);
                  return (
                    <div key={reason} className="space-y-1.5 rounded-md border border-border bg-background p-3">
                      <div className="flex items-center justify-between gap-2">
                        <code className="truncate font-mono text-[11px] font-medium text-foreground">{reason}</code>
                        <span className="shrink-0 font-mono text-xs font-semibold text-foreground">
                          {count} ({pct}%)
                        </span>
                      </div>
                      <div className="h-1.5 w-full overflow-hidden rounded-full bg-surface-muted" aria-hidden="true">
                        <div className="h-full bg-warning" style={{ width: `${pct}%` }} />
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              <select
                aria-label="Filter by delay reason"
                value={reasonFilter}
                onChange={(e) => setReasonFilter(e.target.value)}
                className="h-9 rounded-md border border-border bg-background px-2.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <option value="ALL">All reasons</option>
                {reasonCounts.map(([reason]) => (
                  <option key={reason} value={reason}>
                    {reason}
                  </option>
                ))}
              </select>
              <select
                aria-label="Filter by severity"
                value={severityFilter}
                onChange={(e) => setSeverityFilter(e.target.value)}
                className="h-9 rounded-md border border-border bg-background px-2.5 text-xs text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                <option value="ALL">All severities</option>
                <option value="high">high</option>
                <option value="medium">medium</option>
                <option value="low">low</option>
              </select>
              <span className="ml-auto text-[11px] text-muted-foreground">
                Showing {filteredOrders.length} of {data.orders.length} delayed order(s) (sorted by elapsed desc)
              </span>
            </div>

            <div className="overflow-x-auto rounded-md border border-border">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-border bg-surface-muted text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
                  <tr>
                    <th className="px-3 py-2.5">Order</th>
                    <th className="px-3 py-2.5">Status / Payment</th>
                    <th className="px-3 py-2.5">Rider</th>
                    <th className="px-3 py-2.5">Primary Reason</th>
                    <th className="px-3 py-2.5">Severity</th>
                    <th className="px-3 py-2.5 text-right">Elapsed</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-border bg-surface">
                  {filteredOrders.map((item) => {
                    const isExpanded = expandedOrderIds.has(item.order_id);
                    const dc = item.delay_classification;
                    return (
                      <Fragment key={item.order_id}>
                        <tr className="hover:bg-surface-muted/60">
                          <td className="px-3 py-2.5 font-mono text-[11px]">
                            <button
                              type="button"
                              onClick={() => toggleExpand(item.order_id)}
                              aria-expanded={isExpanded}
                              className="inline-flex items-center gap-1 text-foreground hover:text-primary focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                            >
                              {isExpanded ? (
                                <ChevronDown className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                              ) : (
                                <ChevronRight className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                              )}
                              <span className="max-w-[140px] truncate">{item.order_id}</span>
                            </button>
                          </td>
                          <td className="px-3 py-2.5 font-mono text-[11px] text-foreground">
                            {item.status} / <span className="text-muted-foreground">{item.payment_status}</span>
                          </td>
                          <td className="max-w-[140px] truncate px-3 py-2.5 font-mono text-[11px] text-muted-foreground">
                            {item.assigned_rider_id ?? '—'}
                          </td>
                          <td className="px-3 py-2.5">
                            <code className="font-mono text-[11px] text-foreground">{dc.primary_reason}</code>
                          </td>
                          <td className="px-3 py-2.5">
                            <Badge variant={severityVariant(dc.severity)}>{dc.severity}</Badge>
                          </td>
                          <td className="px-3 py-2.5 text-right font-mono text-[11px] text-foreground">
                            {formatElapsed(dc.elapsed_seconds)}
                          </td>
                        </tr>
                        {isExpanded && (
                          <tr className="bg-background">
                            <td colSpan={6} className="px-4 py-3">
                              <div className="space-y-2">
                                <p className="font-mono text-[11px] text-muted-foreground">
                                  order_id: <span className="text-foreground">{item.order_id}</span> · reasons:{' '}
                                  <span className="text-foreground">{dc.reasons.join(', ') || 'none'}</span>
                                </p>
                                <pre className="overflow-x-auto rounded border border-border bg-surface p-2.5 font-mono text-[11px] text-foreground">
                                  <code>{JSON.stringify(dc.details, null, 2)}</code>
                                </pre>
                              </div>
                            </td>
                          </tr>
                        )}
                      </Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </>
        )}

        {lastUpdatedAt && (
          <p className="border-t border-border pt-3 font-mono text-[11px] text-muted-foreground">
            Last updated: {lastUpdatedAt.toLocaleTimeString()}
          </p>
        )}
      </CardContent>
    </Card>
  );
}
