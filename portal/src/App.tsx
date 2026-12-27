import { lazy, Suspense } from 'react';
import { BrowserRouter, Route, Routes } from 'react-router-dom';
import { Card, CardContent } from '@/components/ui/card';
import { AuthProvider } from '@/context/AuthContext';
import { PortalLayout } from '@/layouts/PortalLayout';
import { GuidesPage } from '@/pages/GuidesPage';
import { OpsPage } from '@/pages/OpsPage';
import { OverviewPage } from '@/pages/OverviewPage';
import { PlaygroundPage } from '@/pages/PlaygroundPage';
import { SupportPage } from '@/pages/SupportPage';
import { TrackingPage } from '@/pages/TrackingPage';

const ReferencePage = lazy(() =>
  import('@/pages/ReferencePage').then((module) => ({ default: module.ReferencePage })),
);

function ReferenceLoadingFallback() {
  return (
    <Card role="status" aria-live="polite" aria-busy="true">
      <CardContent className="flex flex-col gap-4 py-8">
        <div className="flex items-center gap-3">
          <span
            aria-hidden="true"
            className="h-4 w-4 animate-spin rounded-full border-2 border-border border-t-primary"
          />
          <p className="text-sm font-medium text-foreground">Loading interactive API Reference…</p>
        </div>
        <div className="space-y-2.5" aria-hidden="true">
          <div className="h-4 w-2/3 rounded bg-surface-muted" />
          <div className="h-4 w-1/2 rounded bg-surface-muted" />
          <div className="h-40 w-full rounded bg-surface-muted" />
        </div>
      </CardContent>
    </Card>
  );
}

export function App() {
  return (
    <AuthProvider>
      <BrowserRouter>
      <Routes>
        <Route element={<PortalLayout />}>
          <Route index element={<OverviewPage />} />
          <Route
            path="/reference"
            element={
              <Suspense fallback={<ReferenceLoadingFallback />}>
                <ReferencePage />
              </Suspense>
            }
          />
          <Route path="/playground" element={<PlaygroundPage />} />
          <Route path="/tracking" element={<TrackingPage />} />
          <Route path="/support" element={<SupportPage />} />
          <Route path="/ops" element={<OpsPage />} />
          <Route path="/guides" element={<GuidesPage />} />
        </Route>
      </Routes>
    </BrowserRouter>
    </AuthProvider>
  );
}
