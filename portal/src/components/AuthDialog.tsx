import { LogOut, RefreshCw, Shield, X } from 'lucide-react';
import { useEffect, useRef, useState, type FormEvent } from 'react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useAuth } from '@/context/AuthContext';
import type { PublicUserRole } from '@/types/auth';

interface AuthDialogProps {
  open: boolean;
  onClose: () => void;
  returnFocusRef?: React.RefObject<HTMLButtonElement | null>;
}

type AuthTab = 'login' | 'register';

const INPUT_CLASS =
  'flex h-10 w-full rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export function AuthDialog({ open, onClose, returnFocusRef }: AuthDialogProps) {
  const { user, isAuthenticated, isLoading, error, login, register, refreshProfile, logout, clearError } = useAuth();
  const [tab, setTab] = useState<AuthTab>('login');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [name, setName] = useState('');
  const [role, setRole] = useState<PublicUserRole>('customer');
  const [restaurantName, setRestaurantName] = useState('');
  const [riderCapacity, setRiderCapacity] = useState('2');
  const [lat, setLat] = useState('');
  const [lng, setLng] = useState('');
  const [localError, setLocalError] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const wasOpenRef = useRef(false);

  useEffect(() => {
    if (!open) {
      if (wasOpenRef.current) {
        wasOpenRef.current = false;
        returnFocusRef?.current?.focus();
      }
      return;
    }

    wasOpenRef.current = true;
    closeButtonRef.current?.focus();

    const getFocusable = (): HTMLElement[] => {
      const container = dialogRef.current;
      if (!container) {
        return [];
      }
      return Array.from(
        container.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key === 'Tab') {
        const focusable = getFocusable();
        if (focusable.length === 0) {
          return;
        }
        const first = focusable[0];
        const last = focusable[focusable.length - 1];
        const active = document.activeElement as HTMLElement | null;
        if (event.shiftKey) {
          if (active === first || !dialogRef.current?.contains(active)) {
            event.preventDefault();
            last.focus();
          }
        } else if (active === last || !dialogRef.current?.contains(active)) {
          event.preventDefault();
          first.focus();
        }
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, onClose, returnFocusRef]);

  if (!open) {
    return null;
  }

  const switchTab = (next: AuthTab) => {
    setTab(next);
    setLocalError(null);
    setStatusMessage(null);
    clearError();
  };

  const handleLogin = async (event: FormEvent) => {
    event.preventDefault();
    setLocalError(null);
    setStatusMessage(null);
    if (!email.trim() || !password) {
      setLocalError('Email and password are required.');
      return;
    }
    try {
      await login({ email: email.trim(), password });
      setPassword('');
      setStatusMessage('Signed in successfully.');
    } catch {
      // Error surfaced via AuthContext
    }
  };

  const handleRegister = async (event: FormEvent) => {
    event.preventDefault();
    setLocalError(null);
    setStatusMessage(null);

    if (!name.trim() || !email.trim() || password.length < 6) {
      setLocalError('Name, valid email, and a password of at least 6 characters are required.');
      return;
    }

    const parsedLat = lat.trim() ? Number(lat) : undefined;
    const parsedLng = lng.trim() ? Number(lng) : undefined;
    if (parsedLat !== undefined && (Number.isNaN(parsedLat) || parsedLat < -90 || parsedLat > 90)) {
      setLocalError('Latitude must be between -90 and 90.');
      return;
    }
    if (parsedLng !== undefined && (Number.isNaN(parsedLng) || parsedLng < -180 || parsedLng > 180)) {
      setLocalError('Longitude must be between -180 and 180.');
      return;
    }

    const parsedCap = Number(riderCapacity);
    if (role === 'rider' && (Number.isNaN(parsedCap) || parsedCap < 1 || parsedCap > 20)) {
      setLocalError('Rider capacity must be between 1 and 20.');
      return;
    }

    try {
      await register({
        email: email.trim(),
        password,
        name: name.trim(),
        role,
        ...(role === 'restaurant' && restaurantName.trim() ? { restaurant_name: restaurantName.trim() } : {}),
        ...(role === 'restaurant' && parsedLat !== undefined ? { lat: parsedLat } : {}),
        ...(role === 'restaurant' && parsedLng !== undefined ? { lng: parsedLng } : {}),
        ...(role === 'rider' ? { rider_capacity: Math.trunc(parsedCap) } : {}),
      });
      setPassword('');
      setStatusMessage('Account created and signed in.');
    } catch {
      // Error surfaced via AuthContext
    }
  };

  const displayedError = localError ?? error;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <button
        type="button"
        aria-hidden="true"
        tabIndex={-1}
        className="fixed inset-0 bg-black/50"
        onClick={onClose}
      />
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="auth-dialog-title"
        className="relative z-10 w-full max-w-md rounded-lg border border-border bg-surface text-foreground shadow-xl"
      >
        <div className="flex items-center justify-between border-b border-border px-5 py-4">
          <div className="flex items-center gap-2">
            <Shield className="h-4 w-4 text-primary" aria-hidden="true" />
            <h2 id="auth-dialog-title" className="text-base font-semibold">
              {isAuthenticated ? 'Account & Session' : 'Authentication'}
            </h2>
          </div>
          <Button
            ref={closeButtonRef}
            variant="ghost"
            size="icon"
            className="h-8 w-8"
            aria-label="Close authentication dialog"
            onClick={onClose}
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </Button>
        </div>

        <div className="space-y-4 p-5">
          {displayedError && (
            <div
              role="alert"
              className="rounded-md border border-primary/30 bg-primary-subtle px-3 py-2.5 text-xs font-medium text-primary"
            >
              {displayedError}
            </div>
          )}

          {statusMessage && (
            <div
              role="status"
              aria-live="polite"
              className="rounded-md border border-healthy/30 bg-healthy-subtle px-3 py-2.5 text-xs font-medium text-healthy"
            >
              {statusMessage}
            </div>
          )}

          {isAuthenticated && user ? (
            <div className="space-y-4">
              <div className="space-y-2 rounded-md border border-border bg-background p-4 text-sm">
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold text-foreground">{user.name}</span>
                  <Badge variant="primary">{user.role}</Badge>
                </div>
                <p className="text-xs text-muted-foreground">{user.email}</p>
                <div className="space-y-1 border-t border-border pt-2 font-mono text-[11px] text-muted-foreground">
                  <p className="break-all">user_id: {user.id}</p>
                  {user.rider_id && <p className="break-all">rider_id: {user.rider_id}</p>}
                  {user.restaurant_id && <p className="break-all">restaurant_id: {user.restaurant_id}</p>}
                </div>
              </div>

              <p className="text-xs leading-relaxed text-muted-foreground">
                Access token is stored in <strong>React memory only</strong>. Refreshing the page clears the session.
              </p>

              <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
                <Button
                  variant="outline"
                  size="sm"
                  disabled={isLoading}
                  onClick={async () => {
                    setStatusMessage(null);
                    const updated = await refreshProfile();
                    if (updated) {
                      setStatusMessage('Profile refreshed from /api/auth/me.');
                    }
                  }}
                >
                  <RefreshCw className={`h-3.5 w-3.5 ${isLoading ? 'animate-spin' : ''}`} aria-hidden="true" />
                  <span>Refresh profile</span>
                </Button>
                <Button
                  variant="default"
                  size="sm"
                  onClick={() => {
                    logout();
                    setStatusMessage(null);
                    setLocalError(null);
                  }}
                >
                  <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
                  <span>Sign out</span>
                </Button>
              </div>
            </div>
          ) : (
            <div className="space-y-4">
              <div role="tablist" aria-label="Authentication mode" className="grid grid-cols-2 gap-1 rounded-md bg-surface-muted p-1">
                <button
                  type="button"
                  role="tab"
                  aria-selected={tab === 'login'}
                  onClick={() => switchTab('login')}
                  className={`rounded px-3 py-1.5 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                    tab === 'login' ? 'bg-surface text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'
                  }`}
                >
                  Sign in
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={tab === 'register'}
                  onClick={() => switchTab('register')}
                  className={`rounded px-3 py-1.5 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                    tab === 'register'
                      ? 'bg-surface text-foreground shadow-sm'
                      : 'text-muted-foreground hover:text-foreground'
                  }`}
                >
                  Register
                </button>
              </div>

              {tab === 'login' ? (
                <form onSubmit={handleLogin} className="space-y-3" noValidate>
                  <div className="space-y-1">
                    <label htmlFor="auth-login-email" className="text-xs font-medium text-foreground">
                      Email
                    </label>
                    <input
                      id="auth-login-email"
                      type="email"
                      autoComplete="email"
                      required
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      className={INPUT_CLASS}
                      placeholder="you@example.com"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="auth-login-password" className="text-xs font-medium text-foreground">
                      Password
                    </label>
                    <input
                      id="auth-login-password"
                      type="password"
                      autoComplete="current-password"
                      required
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      className={INPUT_CLASS}
                    />
                  </div>
                  <Button type="submit" className="w-full" disabled={isLoading}>
                    {isLoading ? 'Signing in…' : 'Sign in'}
                  </Button>
                </form>
              ) : (
                <form onSubmit={handleRegister} className="space-y-3" noValidate>
                  <div className="space-y-1">
                    <label htmlFor="auth-reg-name" className="text-xs font-medium text-foreground">
                      Name
                    </label>
                    <input
                      id="auth-reg-name"
                      type="text"
                      autoComplete="name"
                      required
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      className={INPUT_CLASS}
                      placeholder="Alex Rivera"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="auth-reg-email" className="text-xs font-medium text-foreground">
                      Email
                    </label>
                    <input
                      id="auth-reg-email"
                      type="email"
                      autoComplete="email"
                      required
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      className={INPUT_CLASS}
                      placeholder="you@example.com"
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="auth-reg-password" className="text-xs font-medium text-foreground">
                      Password (min 6 characters)
                    </label>
                    <input
                      id="auth-reg-password"
                      type="password"
                      autoComplete="new-password"
                      minLength={6}
                      required
                      value={password}
                      onChange={(e) => setPassword(e.target.value)}
                      className={INPUT_CLASS}
                    />
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="auth-reg-role" className="text-xs font-medium text-foreground">
                      Role
                    </label>
                    <select
                      id="auth-reg-role"
                      value={role}
                      onChange={(e) => setRole(e.target.value as PublicUserRole)}
                      className={INPUT_CLASS}
                    >
                      <option value="customer">customer</option>
                      <option value="restaurant">restaurant</option>
                      <option value="rider">rider</option>
                    </select>
                    <p className="text-[11px] text-muted-foreground">
                      Admin accounts cannot be self-registered; use <code className="font-mono">bootstrap_admin.py</code>.
                    </p>
                  </div>

                  {role === 'restaurant' && (
                    <div className="space-y-2 rounded-md border border-border bg-background p-3">
                      <div className="space-y-1">
                        <label htmlFor="auth-reg-rest" className="text-xs font-medium text-foreground">
                          Restaurant name (optional)
                        </label>
                        <input
                          id="auth-reg-rest"
                          type="text"
                          value={restaurantName}
                          onChange={(e) => setRestaurantName(e.target.value)}
                          className={INPUT_CLASS}
                        />
                      </div>
                      <div className="grid grid-cols-2 gap-2">
                        <div className="space-y-1">
                          <label htmlFor="auth-reg-lat" className="text-xs font-medium text-foreground">
                            Lat (optional)
                          </label>
                          <input
                            id="auth-reg-lat"
                            type="number"
                            step="any"
                            value={lat}
                            onChange={(e) => setLat(e.target.value)}
                            className={INPUT_CLASS}
                            placeholder="12.9716"
                          />
                        </div>
                        <div className="space-y-1">
                          <label htmlFor="auth-reg-lng" className="text-xs font-medium text-foreground">
                            Lng (optional)
                          </label>
                          <input
                            id="auth-reg-lng"
                            type="number"
                            step="any"
                            value={lng}
                            onChange={(e) => setLng(e.target.value)}
                            className={INPUT_CLASS}
                            placeholder="77.5946"
                          />
                        </div>
                      </div>
                    </div>
                  )}

                  {role === 'rider' && (
                    <div className="space-y-1">
                      <label htmlFor="auth-reg-cap" className="text-xs font-medium text-foreground">
                        Rider capacity (1–20)
                      </label>
                      <input
                        id="auth-reg-cap"
                        type="number"
                        min={1}
                        max={20}
                        value={riderCapacity}
                        onChange={(e) => setRiderCapacity(e.target.value)}
                        className={INPUT_CLASS}
                      />
                    </div>
                  )}

                  <Button type="submit" className="w-full" disabled={isLoading}>
                    {isLoading ? 'Creating account…' : 'Create account'}
                  </Button>
                </form>
              )}

              <p className="text-[11px] leading-relaxed text-muted-foreground">
                Tokens are held strictly in memory (never in localStorage, sessionStorage, cookies, or URLs).
              </p>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
