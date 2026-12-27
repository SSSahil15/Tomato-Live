export type PublicUserRole = 'customer' | 'restaurant' | 'rider';
export type UserRole = PublicUserRole | 'admin';

export interface RegisterPayload {
  email: string;
  password: string;
  name: string;
  role: PublicUserRole;
  restaurant_name?: string;
  lat?: number;
  lng?: number;
  rider_capacity?: number;
}

export interface LoginPayload {
  email: string;
  password: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  user_id: string;
  role: UserRole;
  rider_id?: string | null;
  restaurant_id?: string | null;
}

export interface MeResponse {
  id: string;
  email: string;
  name: string;
  role: UserRole;
  rider_id?: string | null;
  restaurant_id?: string | null;
}

export interface ApiErrorEnvelope {
  error?: {
    code?: string;
    message?: string;
    details?: Record<string, unknown>;
  };
}
