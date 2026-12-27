import {
  Activity,
  BookOpen,
  Bot,
  FileCode2,
  Home,
  Menu,
  PanelLeftClose,
  PanelLeftOpen,
  Play,
  Radio,
  X,
} from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { NavLink, Outlet, useLocation } from 'react-router-dom';
import { AuthHeaderControl } from '@/components/AuthHeaderControl';
import { BrandMark } from '@/components/BrandMark';
import { ThemeToggle } from '@/components/ThemeToggle';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { useBackendHealth } from '@/hooks/useBackendHealth';
import { useTheme } from '@/hooks/useTheme';
import { PORTAL_NAV_ITEMS } from '@/lib/navigation';
import { cn } from '@/lib/utils';
import type { BackendHealthState } from '@/types/health';
import type { PortalOutletContext } from '@/types/layout';

const NAV_ICONS: Record<string, typeof Home> = {
  overview: Home,
  reference: FileCode2,
  playground: Play,
  tracking: Radio,
  support: Bot,
  ops: Activity,
  guides: BookOpen,
};

const STATUS_BADGE_META: Record<
  BackendHealthState,
  { label: string; variant: 'healthy' | 'warning' | 'neutral'; dotClass: string }
> = {
  checking: { label: 'API: Checking…', variant: 'neutral', dotClass: 'bg-muted-foreground animate-pulse' },
  healthy: { label: 'API: Healthy', variant: 'healthy', dotClass: 'bg-healthy' },
  degraded: { label: 'API: Degraded', variant: 'warning', dotClass: 'bg-warning' },
  disconnected: { label: 'API: Disconnected', variant: 'warning', dotClass: 'bg-warning' },
  error: { label: 'API: Error', variant: 'primary' as 'warning', dotClass: 'bg-primary' },
};

export function PortalLayout() {
  const { theme, toggleTheme } = useTheme();
  const health = useBackendHealth();
  const location = useLocation();
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);
  const menuButtonRef = useRef<HTMLButtonElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const drawerRef = useRef<HTMLElement | null>(null);
  const wasDrawerOpenRef = useRef(false);

  // Close mobile drawer on route change
  useEffect(() => {
    setMobileMenuOpen(false);
  }, [location.pathname]);

  // Move focus into mobile drawer on open, trap Tab/Shift+Tab, close on Escape,
  // and restore focus to menu trigger when closed.
  useEffect(() => {
    if (!mobileMenuOpen) {
      if (wasDrawerOpenRef.current) {
        wasDrawerOpenRef.current = false;
        menuButtonRef.current?.focus();
      }
      return;
    }

    wasDrawerOpenRef.current = true;
    closeButtonRef.current?.focus();

    const getFocusable = (): HTMLElement[] => {
      const container = drawerRef.current;
      if (!container) {
        return [];
      }
      return Array.from(
        container.querySelectorAll<HTMLElement>(
          'a[href], button:not([disabled]), [tabindex]:not([tabindex="-1"])',
        ),
      );
    };

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        setMobileMenuOpen(false);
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
          if (active === first || !drawerRef.current?.contains(active)) {
            event.preventDefault();
            last.focus();
          }
        } else if (active === last || !drawerRef.current?.contains(active)) {
          event.preventDefault();
          first.focus();
        }
      }
    };

    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [mobileMenuOpen]);

  const activeItem = PORTAL_NAV_ITEMS.find((item) => item.path === location.pathname) ?? PORTAL_NAV_ITEMS[0];

  const renderNavLinks = (collapsed: boolean) => (
    <ul className="flex flex-col gap-1" role="list">
      {PORTAL_NAV_ITEMS.map((item) => {
        const Icon = NAV_ICONS[item.id] ?? Home;
        return (
          <li key={item.id}>
            <NavLink
              to={item.path}
              end={item.path === '/'}
              title={collapsed ? item.label : undefined}
              className={({ isActive }) =>
                cn(
                  'flex min-h-[40px] items-center gap-3 rounded-md px-3 py-2 text-sm font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                  collapsed && 'justify-center px-2',
                  isActive
                    ? 'bg-primary-subtle text-primary'
                    : 'text-muted-foreground hover:bg-surface-muted hover:text-foreground',
                )
              }
            >
              <Icon className="h-4 w-4 shrink-0" aria-hidden="true" />
              {!collapsed && <span className="whitespace-nowrap">{item.label}</span>}
              {!collapsed && item.phaseBadge && (
                <span className="ml-auto shrink-0 whitespace-nowrap rounded border border-border bg-surface px-1.5 py-0.5 font-mono text-[10px] font-medium text-muted-foreground">
                  {item.phaseBadge}
                </span>
              )}
            </NavLink>
          </li>
        );
      })}
    </ul>
  );

  return (
    <div className="flex min-h-screen bg-background text-foreground">
      <a href="#main-content" className="skip-link">
        Skip to main content
      </a>

      {/* Desktop Sidebar */}
      <aside
        aria-label="Primary sidebar"
        className={cn(
          'hidden shrink-0 flex-col border-r border-border bg-surface transition-[width] duration-150 lg:flex',
          sidebarCollapsed ? 'w-[72px]' : 'w-72',
        )}
      >
        <div className={cn('flex h-16 items-center border-b border-border px-4', sidebarCollapsed && 'justify-center px-2')}>
          <NavLink to="/" className="rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring">
            <BrandMark compact={sidebarCollapsed} />
          </NavLink>
        </div>

        <nav aria-label="Portal navigation" className="flex-1 overflow-y-auto p-3">
          {renderNavLinks(sidebarCollapsed)}
        </nav>

        <div className="border-t border-border p-3">
          <Button
            variant="ghost"
            size={sidebarCollapsed ? 'icon' : 'sm'}
            onClick={() => setSidebarCollapsed((prev) => !prev)}
            aria-label={sidebarCollapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            aria-expanded={!sidebarCollapsed}
            className={cn('w-full', !sidebarCollapsed && 'justify-start text-muted-foreground')}
          >
            {sidebarCollapsed ? (
              <PanelLeftOpen className="h-4 w-4" aria-hidden="true" />
            ) : (
              <>
                <PanelLeftClose className="h-4 w-4" aria-hidden="true" />
                <span>Collapse sidebar</span>
              </>
            )}
          </Button>
        </div>
      </aside>

      {/* Mobile Navigation Drawer */}
      {mobileMenuOpen && (
        <div className="fixed inset-0 z-50 flex lg:hidden" role="dialog" aria-modal="true" aria-label="Navigation menu">
          <button
            type="button"
            aria-hidden="true"
            tabIndex={-1}
            className="fixed inset-0 bg-black/40"
            onClick={() => setMobileMenuOpen(false)}
          />
          <aside
            ref={drawerRef}
            className="relative z-10 flex w-80 max-w-[85vw] flex-col border-r border-border bg-surface shadow-lg"
          >
            <div className="flex h-16 items-center justify-between border-b border-border px-4">
              <BrandMark />
              <Button
                ref={closeButtonRef}
                variant="ghost"
                size="icon"
                aria-label="Close navigation menu"
                onClick={() => setMobileMenuOpen(false)}
              >
                <X className="h-5 w-5" aria-hidden="true" />
              </Button>
            </div>
            <nav aria-label="Mobile navigation" className="flex-1 overflow-y-auto p-3">
              {renderNavLinks(false)}
            </nav>
            <div className="border-t border-border p-4">
              <Badge variant="neutral">Phase 2 Scaffold</Badge>
            </div>
          </aside>
        </div>
      )}

      {/* Main Column */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 flex h-16 items-center justify-between gap-4 border-b border-border bg-surface px-4 sm:px-6">
          <div className="flex min-w-0 items-center gap-3">
            <Button
              ref={menuButtonRef}
              variant="outline"
              size="icon"
              className="lg:hidden"
              aria-label="Open navigation menu"
              aria-expanded={mobileMenuOpen}
              onClick={() => setMobileMenuOpen(true)}
            >
              <Menu className="h-5 w-5" aria-hidden="true" />
            </Button>
            <div className="min-w-0 lg:hidden">
              <BrandMark />
            </div>
            <div className="hidden min-w-0 items-center gap-2 lg:flex">
              <span className="truncate text-sm font-semibold text-foreground">{activeItem.label}</span>
              <span aria-hidden="true" className="text-muted-foreground">/</span>
              <span className="truncate text-sm text-muted-foreground">{activeItem.description}</span>
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-2.5">
            <Badge
              variant={health.overallState === 'error' ? 'primary' : STATUS_BADGE_META[health.overallState].variant}
              className="hidden sm:inline-flex"
              aria-live="polite"
            >
              <span
                className={cn('h-1.5 w-1.5 rounded-full', STATUS_BADGE_META[health.overallState].dotClass)}
                aria-hidden="true"
              />
              {STATUS_BADGE_META[health.overallState].label}
            </Badge>
            <AuthHeaderControl />
            <ThemeToggle theme={theme} onToggle={toggleTheme} />
          </div>
        </header>

        <main id="main-content" className="flex-1 px-4 py-8 sm:px-6 lg:px-10">
          <div className={cn('mx-auto w-full', location.pathname === '/reference' ? 'max-w-[1440px]' : 'max-w-6xl')}>
            <Outlet context={{ theme, health } satisfies PortalOutletContext} />
          </div>
        </main>

        <footer className="border-t border-border bg-surface px-4 py-5 text-xs text-muted-foreground sm:px-6 lg:px-10">
          <div className="mx-auto flex w-full max-w-6xl flex-col items-start justify-between gap-2 sm:flex-row sm:items-center">
            <p>Tomato Live Developer Platform · FastAPI, PostgreSQL 16, Redis 7</p>
            <p className="font-mono text-[11px]">Portal v0.2.0 (Phase 3)</p>
          </div>
        </footer>
      </div>
    </div>
  );
}
