import type { DelayClassification } from '@/types/support';

export interface RedisMemoryMetrics {
  used_memory_bytes: number | null;
  maxmemory_bytes: number | null;
  memory_utilization_ratio: number | null;
}

export interface SurgeSnapshot {
  surge_active: boolean;
  ready_unassigned_orders: number;
  available_online_riders: number;
  demand_supply_ratio: number;
  surge_multiplier: number;
  demand_window_seconds: number;
  computed_at: string;
}

export interface OpsMetricsResponse {
  dispatch_stream_length: number;
  redis_memory: RedisMemoryMetrics;
  active_workers: number;
  worker_heartbeats: string[];
  outbox_counts: Record<string, number>;
  oldest_pending_outbox_age_seconds: number;
  pending_offers: number;
  expired_offers: number;
  online_riders: number;
  stale_riders: number;
  surge: SurgeSnapshot;
}

export interface DelayedOrderItem {
  order_id: string;
  status: string;
  payment_status: string;
  assigned_rider_id: string | null;
  delay_classification: DelayClassification;
}

export interface OpsDelaysResponse {
  count: number;
  orders: DelayedOrderItem[];
}
