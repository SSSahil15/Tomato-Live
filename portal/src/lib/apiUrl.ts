/**
 * Shared API URL builder for the Tomato Live Developer Portal.
 *
 * When VITE_API_BASE_URL is unset or empty, relative paths are preserved so
 * local Vite dev proxy and same-origin Docker/Nginx deployments keep working.
 * When set (for example on Vercel targeting a Render backend), paths are
 * joined cleanly without double slashes while preserving query parameters.
 */

export function normalizeApiBaseUrl(raw?: string | null): string {
  if (!raw) {
    return '';
  }
  return raw.trim().replace(/\/+$/, '');
}

export function resolveApiUrl(path: string, baseUrl?: string | null): string {
  if (!path) {
    return normalizeApiBaseUrl(baseUrl);
  }
  if (/^https?:\/\//i.test(path)) {
    return path;
  }
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  const normalizedBase = normalizeApiBaseUrl(baseUrl);
  if (!normalizedBase) {
    return normalizedPath;
  }
  return `${normalizedBase}${normalizedPath}`;
}

export function getApiBaseUrl(): string {
  const env = (import.meta as ImportMeta & { env?: Record<string, string | undefined> }).env;
  return normalizeApiBaseUrl(env?.VITE_API_BASE_URL);
}

export function apiUrl(path: string): string {
  return resolveApiUrl(path, getApiBaseUrl());
}
