import { apiUrl } from '@/lib/apiUrl';
import type { ApiErrorEnvelope } from '@/types/auth';

export class ApiClientError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details?: Record<string, unknown>;

  constructor(status: number, code: string, message: string, details?: Record<string, unknown>) {
    super(message);
    this.name = 'ApiClientError';
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

export interface ApiRequestOptions extends Omit<RequestInit, 'headers'> {
  token?: string | null;
  headers?: Record<string, string>;
  timeoutMs?: number;
}

const DEFAULT_TIMEOUT_MS = 10_000;

export async function apiFetch<T>(path: string, options: ApiRequestOptions = {}): Promise<T> {
  const { token, headers = {}, timeoutMs = DEFAULT_TIMEOUT_MS, ...rest } = options;

  const requestHeaders: Record<string, string> = {
    Accept: 'application/json',
    ...headers,
  };

  if (rest.body !== undefined && !requestHeaders['Content-Type']) {
    requestHeaders['Content-Type'] = 'application/json';
  }

  if (token) {
    requestHeaders.Authorization = `Bearer ${token}`;
  }

  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);

  let response: Response;
  try {
    response = await fetch(apiUrl(path), {
      ...rest,
      headers: requestHeaders,
      cache: 'no-store',
      signal: controller.signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') {
      throw new ApiClientError(0, 'TIMEOUT', 'Request timed out. Please try again.');
    }
    throw new ApiClientError(0, 'NETWORK_ERROR', 'Unable to reach the backend API.');
  } finally {
    window.clearTimeout(timer);
  }

  let data: unknown = null;
  const contentType = response.headers.get('content-type') ?? '';
  if (contentType.includes('application/json')) {
    try {
      data = await response.json();
    } catch {
      data = null;
    }
  }

  if (!response.ok) {
    const errBody = data as ApiErrorEnvelope | null;
    const code = errBody?.error?.code ?? `HTTP_${response.status}`;
    const message =
      errBody?.error?.message ??
      (response.status === 401
        ? 'Authentication failed or session expired.'
        : response.status === 429
          ? 'Too many requests. Please wait before trying again.'
          : `Request failed with HTTP ${response.status}.`);
    throw new ApiClientError(response.status, code, message, errBody?.error?.details);
  }

  return data as T;
}
