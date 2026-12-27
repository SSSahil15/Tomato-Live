import { Flame, RefreshCw } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import type { SectionState } from '@/hooks/useOpsDashboard';
import type { SurgeSnapshot } from '@/types/ops';

interface SurgeMonitorSectionProps {
  state: SectionState<SurgeSnapshot>;
  onRefresh: () => void;
}

export function SurgeMonitorSection({ state, onRefresh }: SurgeMonitorSectionProps) {
  const { data: surge, isLoading, errorStatus, errorMessage, lastUpdatedAt } = state;

  const totalVolume = surge ? surge.ready_unassigned_orders + surge.available_online_riders : 0;
  const demandSharePct =
    surge && totalVolume > 0 ? Math.round((surge.ready_unassigned_orders / totalVolume) * 100) : 0;
  const supplySharePct = surge && totalVolume > 0 ? 100 - demandSharePct : 0;

  return (
    <Card id="ops-surge" aria-labelledby="surge-monitor-heading" className="scroll-mt-24">
      <CardHeader className="flex flex-col justify-between gap-3 border-b border-border pb-4 sm:flex-row sm:items-center">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <Flame className="h-4 w-4 text-primary" aria-hidden="true" />
            <CardTitle id="surge-monitor-heading" className="text-base">
              B. Surge Monitoring
            </CardTitle>
            {surge && (
              <Badge variant={surge.surge_active ? 'warning' : 'healthy'}>
                {surge.surge_active ? `Active Surge (${surge.surge_multiplier}×)` : 'Normal'}
              </Badge>
            )}
          </div>
          <CardDescription className="text-xs">
            City-wide snapshot from <code className="font-mono">GET /api/support/ops/surge</code> (hydrated from{' '}
            <code className="font-mono">/ops/metrics</code> on unified refresh). Priority-only; never alters customer pricing.
          </CardDescription>
        </div>

        <Button variant="outline" size="sm" onClick={onRefresh} disabled={isLoading}>
          <RefreshCw className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`} aria-hidden="true" />
          <span>{isLoading ? 'Refreshing…' : 'Refresh surge'}</span>
        </Button>
      </CardHeader>

      <CardContent className="space-y-4 pt-5">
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

        {!surge && isLoading && (
          <p role="status" aria-live="polite" className="py-6 text-center text-xs text-muted-foreground">
            Loading surge snapshot…
          </p>
        )}

        {!surge && !isLoading && !errorMessage && (
          <p className="py-6 text-center text-xs text-muted-foreground">No surge snapshot available yet.</p>
        )}

        {surge && (
          <>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
              <div className="rounded-md border border-border bg-background p-3">
                <p className="text-[11px] text-muted-foreground">Surge Multiplier</p>
                <p className="mt-1 font-mono text-xl font-bold text-foreground">{surge.surge_multiplier}×</p>
              </div>
              <div className="rounded-md border border-border bg-background p-3">
                <p className="text-[11px] text-muted-foreground">Demand / Supply Ratio</p>
                <p className="mt-1 font-mono text-xl font-bold text-foreground">{surge.demand_supply_ratio}</p>
              </div>
              <div className="rounded-md border border-border bg-background p-3">
                <p className="text-[11px] text-muted-foreground">Ready Unassigned</p>
                <p className="mt-1 text-xl font-bold text-foreground">{surge.ready_unassigned_orders}</p>
              </div>
              <div className="rounded-md border border-border bg-background p-3">
                <p className="text-[11px] text-muted-foreground">Available Riders</p>
                <p className="mt-1 text-xl font-bold text-foreground">{surge.available_online_riders}</p>
              </div>
              <div className="rounded-md border border-border bg-background p-3">
                <p className="text-[11px] text-muted-foreground">Demand Window</p>
                <p className="mt-1 font-mono text-xl font-bold text-foreground">{surge.demand_window_seconds}s</p>
              </div>
            </div>

            <div className="space-y-1.5">
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
                <span>
                  Demand vs. Supply Balance ({surge.ready_unassigned_orders} orders / {surge.available_online_riders}{' '}
                  riders)
                </span>
                <span className="font-mono text-[11px]">
                  {totalVolume > 0 ? `${demandSharePct}% demand · ${supplySharePct}% supply` : 'No active volume'}
                </span>
              </div>
              <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-surface-muted" aria-hidden="true">
                {totalVolume > 0 && (
                  <>
                    <div
                      className={surge.surge_active ? 'bg-warning transition-all' : 'bg-primary transition-all'}
                      style={{ width: `${demandSharePct}%` }}
                    />
                    <div className="bg-healthy transition-all" style={{ width: `${supplySharePct}%` }} />
                  </>
                )}
              </div>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border pt-3 text-[11px] text-muted-foreground">
              <span>Scope: City-wide (zone/geohash breakdown is not exposed by the backend).</span>
              <span className="font-mono">
                Computed: {new Date(surge.computed_at).toLocaleString()}
                {lastUpdatedAt ? ` · fetched ${lastUpdatedAt.toLocaleTimeString()}` : ''}
              </span>
            </div>
          </>
        )}
      </CardContent>
    </Card>
  );
}
