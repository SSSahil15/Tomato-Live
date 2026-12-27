import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react';
import { ApiClientError, apiFetch, type ApiRequestOptions } from '@/lib/apiClient';
import type { LoginPayload, MeResponse, RegisterPayload, TokenResponse } from '@/types/auth';

export interface AuthContextValue {
  /** JWT kept exclusively in React memory — never persisted to Web Storage or cookies. */
  token: string | null;
  user: MeResponse | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  error: string | null;
  login: (payload: LoginPayload) => Promise<MeResponse>;
  register: (payload: RegisterPayload) => Promise<MeResponse>;
  refreshProfile: () => Promise<MeResponse | null>;
  handleUnauthorized: (message?: string) => void;
  logout: () => void;
  clearError: () => void;
  authorizedFetch: <T>(path: string, options?: Omit<ApiRequestOptions, 'token'>) => Promise<T>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [token, setToken] = useState<string | null>(null);
  const [user, setUser] = useState<MeResponse | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const logout = useCallback(() => {
    setToken(null);
    setUser(null);
    setError(null);
  }, []);

  const handleUnauthorized = useCallback((message?: string) => {
    setToken(null);
    setUser(null);
    setError(message ?? 'Your session has expired or is invalid. Please sign in again.');
  }, []);

  const clearError = useCallback(() => {
    setError(null);
  }, []);

  const fetchMeWithToken = useCallback(async (accessToken: string): Promise<MeResponse> => {
    return apiFetch<MeResponse>('/api/auth/me', {
      method: 'GET',
      token: accessToken,
    });
  }, []);

  const login = useCallback(
    async (payload: LoginPayload): Promise<MeResponse> => {
      setIsLoading(true);
      setError(null);
      try {
        const tokenData = await apiFetch<TokenResponse>('/api/auth/token', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        const profile = await fetchMeWithToken(tokenData.access_token);
        setToken(tokenData.access_token);
        setUser(profile);
        return profile;
      } catch (err) {
        setToken(null);
        setUser(null);
        const message = err instanceof Error ? err.message : 'Sign in failed.';
        setError(message);
        throw err;
      } finally {
        setIsLoading(false);
      }
    },
    [fetchMeWithToken],
  );

  const register = useCallback(
    async (payload: RegisterPayload): Promise<MeResponse> => {
      setIsLoading(true);
      setError(null);
      try {
        const tokenData = await apiFetch<TokenResponse>('/api/auth/register', {
          method: 'POST',
          body: JSON.stringify(payload),
        });
        const profile = await fetchMeWithToken(tokenData.access_token);
        setToken(tokenData.access_token);
        setUser(profile);
        return profile;
      } catch (err) {
        setToken(null);
        setUser(null);
        const message = err instanceof Error ? err.message : 'Registration failed.';
        setError(message);
        throw err;
      } finally {
        setIsLoading(false);
      }
    },
    [fetchMeWithToken],
  );

  const refreshProfile = useCallback(async (): Promise<MeResponse | null> => {
    if (!token) {
      return null;
    }
    setIsLoading(true);
    setError(null);
    try {
      const profile = await fetchMeWithToken(token);
      setUser(profile);
      return profile;
    } catch (err) {
      if (err instanceof ApiClientError && err.status === 401) {
        handleUnauthorized();
        return null;
      }
      setError(err instanceof Error ? err.message : 'Unable to refresh profile.');
      return null;
    } finally {
      setIsLoading(false);
    }
  }, [token, fetchMeWithToken, handleUnauthorized]);

  const authorizedFetch = useCallback(
    async <T,>(path: string, options: Omit<ApiRequestOptions, 'token'> = {}): Promise<T> => {
      try {
        return await apiFetch<T>(path, { ...options, token });
      } catch (err) {
        if (err instanceof ApiClientError && err.status === 401 && token) {
          handleUnauthorized();
        }
        throw err;
      }
    },
    [token, handleUnauthorized],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      token,
      user,
      isAuthenticated: Boolean(token && user),
      isLoading,
      error,
      login,
      register,
      refreshProfile,
      handleUnauthorized,
      logout,
      clearError,
      authorizedFetch,
    }),
    [token, user, isLoading, error, login, register, refreshProfile, handleUnauthorized, logout, clearError, authorizedFetch],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error('useAuth must be used within an AuthProvider');
  }
  return ctx;
}
