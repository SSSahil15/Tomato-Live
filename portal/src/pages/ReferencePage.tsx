import { ApiReferenceReact } from '@scalar/api-reference-react';
import '@scalar/api-reference-react/style.css';
import { Bot, ExternalLink, FileCode2, RefreshCw } from 'lucide-react';
import { useMemo, useState } from 'react';
import { Link, useOutletContext } from 'react-router-dom';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { apiUrl } from '@/lib/apiUrl';
import type { PortalOutletContext } from '@/types/layout';

const TOMATO_SCALAR_CSS = `
  .tomato-scalar-wrapper {
    --scalar-font: Inter, ui-sans-serif, system-ui, -apple-system, sans-serif;
    --scalar-font-code: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace;
    --scalar-border-radius: 8px;
  }
  .tomato-scalar-wrapper.light-theme {
    --scalar-color-accent: #C62E20;
    --scalar-background-1: #FFFFFF;
    --scalar-background-2: #FAFAFA;
    --scalar-background-3: #F4F4F4;
    --scalar-border-color: #E5E5E5;
  }
  .tomato-scalar-wrapper.dark-theme {
    --scalar-color-accent: #F05A4B;
    --scalar-background-1: #161920;
    --scalar-background-2: #0F1115;
    --scalar-background-3: #20242D;
    --scalar-border-color: #292D36;
  }
  .tomato-scalar-wrapper .api-reference-toolbar,
  .tomato-scalar-wrapper .references-developer-tools {
    display: none !important;
  }
`;

export function ReferencePage() {
  const { theme, health } = useOutletContext<PortalOutletContext>();
  const [reloadKey, setReloadKey] = useState(0);

  const configuration = useMemo(
    () => ({
      url: apiUrl('/openapi.json'),
      theme: 'default' as const,
      darkMode: theme === 'dark',
      forceDarkModeState: (theme === 'dark' ? 'dark' : 'light') as 'dark' | 'light',
      hideDarkModeToggle: true,
      withDefaultFonts: false,
      showSidebar: true,
      layout: 'modern' as const,
      // Disable Scalar's cloud Ask AI drawer (which clips inside the portal and uploads OpenAPI specs to Scalar servers)
      // and hide the localhost Developer Tools banner. Use Tomato Live's own grounded /support page instead.
      agent: { disabled: true },
      showDeveloperTools: 'never' as const,
      customCss: TOMATO_SCALAR_CSS,
    }),
    [theme],
  );

  const isDisconnected = health.apiState === 'disconnected';

  return (
    <div className="flex flex-col gap-5">
      {/* Toolbar */}
      <div className="flex flex-col justify-between gap-4 rounded-lg border border-border bg-surface p-4 sm:flex-row sm:items-center sm:p-5">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <FileCode2 className="h-4 w-4 text-primary" aria-hidden="true" />
            <h1 className="text-xl font-bold tracking-tight text-foreground">API Reference</h1>
            <Badge variant={health.apiState === 'healthy' ? 'healthy' : isDisconnected ? 'warning' : 'neutral'}>
              {health.apiState === 'healthy'
                ? 'Live /openapi.json'
                : isDisconnected
                  ? 'Backend unreachable'
                  : 'Checking schema'}
            </Badge>
          </div>
          <p className="text-xs text-muted-foreground">
            Powered by Scalar from the live FastAPI OpenAPI specification (<code className="font-mono">/openapi.json</code>).
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              health.refresh();
              setReloadKey((k) => k + 1);
            }}
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Reload schema</span>
          </Button>
          <Link
            to="/support"
            className="inline-flex h-9 items-center justify-center gap-1.5 rounded-md border border-border bg-surface px-3 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <Bot className="h-3.5 w-3.5 text-primary" aria-hidden="true" />
            <span>Support AI</span>
          </Link>
          <a
            href={apiUrl('/docs')}
            className="inline-flex h-9 items-center justify-center gap-1.5 rounded-md border border-border bg-surface px-3 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <span>Swagger</span>
            <ExternalLink className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
          </a>
          <a
            href={apiUrl('/redoc')}
            className="inline-flex h-9 items-center justify-center gap-1.5 rounded-md border border-border bg-surface px-3 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <span>ReDoc</span>
            <ExternalLink className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />
          </a>
        </div>
      </div>

      {isDisconnected && (
        <div
          role="alert"
          className="rounded-lg border border-warning/30 bg-warning-subtle px-4 py-3 text-sm text-warning"
        >
          Unable to reach <code className="font-mono">/openapi.json</code> through the proxy. Ensure the FastAPI
          backend is running (for example <code className="font-mono">docker compose up -d</code>) and click{' '}
          <strong>Reload schema</strong>.
        </div>
      )}

      {/* Scalar container */}
      <section
        aria-label="Interactive OpenAPI Reference"
        className={`tomato-scalar-wrapper relative isolate min-h-[600px] rounded-lg border border-border bg-surface ${
          theme === 'dark' ? 'dark-theme' : 'light-theme'
        }`}
      >
        <ApiReferenceReact key={`${theme}-${reloadKey}-clean`} configuration={configuration} />
      </section>
    </div>
  );
}
