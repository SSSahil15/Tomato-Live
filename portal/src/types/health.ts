export type BackendHealthState =
  | 'checking'
  | 'healthy'
  | 'degraded'
  | 'disconnected'
  | 'error';

export interface HealthResponse {
  status: string;
  service: string;
  eval_mode: boolean;
}

export interface ReadyChecks {
  database: string;
  redis: string;
}

export interface ReadyResponse {
  status: 'ready' | 'not_ready' | string;
  checks: ReadyChecks;
}

export interface BackendHealthSnapshot {
  apiState: BackendHealthState;
  databaseState: BackendHealthState;
  redisState: BackendHealthState;
  overallState: BackendHealthState;
  serviceName: string | null;
  evalMode: boolean | null;
  lastCheckedAt: Date | null;
  errorMessage: string | null;
  isRefreshing: boolean;
  refresh: () => void;
}
