export type SseConnectionState =
  | 'idle'
  | 'connecting'
  | 'connected'
  | 'reconnecting'
  | 'disconnected'
  | 'auth_required'
  | 'error';

export interface TrackingEvent {
  id: string;
  event: string;
  receivedAt: string;
  rawData: string;
  data: Record<string, unknown> | null;
}

export interface RiderLocationView {
  riderId: string | null;
  lat: number | null;
  lng: number | null;
  lastSeenAt: string | null;
  isStale: boolean | null;
  locationSource: string | null;
}

export interface OrderTrackingSummary {
  orderId: string | null;
  status: string | null;
  paymentStatus: string | null;
  assignedRiderId: string | null;
  etaSeconds: number | null;
  riderLocation: RiderLocationView | null;
}
