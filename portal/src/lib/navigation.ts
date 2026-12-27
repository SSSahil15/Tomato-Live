import type { NavItem } from '@/types/portal';

export const PORTAL_NAV_ITEMS: readonly NavItem[] = [
  {
    id: 'overview',
    label: 'Overview',
    path: '/',
    description: 'Platform summary, architecture, and getting started',
  },
  {
    id: 'reference',
    label: 'API Reference',
    path: '/reference',
    description: 'Interactive OpenAPI reference powered by Scalar',
  },
  {
    id: 'playground',
    label: 'Playground',
    path: '/playground',
    description: 'Interactive OpenAPI endpoint explorer and request builder',
  },
  {
    id: 'tracking',
    label: 'Live Tracking',
    path: '/tracking',
    description: 'Authenticated SSE stream viewer for order updates and ETA',
  },
  {
    id: 'support',
    label: 'Support AI',
    path: '/support',
    description: 'Grounded support console and backend tool-call inspector',
  },
  {
    id: 'ops',
    label: 'Live Operations',
    path: '/ops',
    description: 'Admin-only dispatch queue, surge, outbox, and rider metrics',
  },
  {
    id: 'guides',
    label: 'Architecture & Guides',
    path: '/guides',
    description: 'State machine, lock order, outbox, and webhook HMAC guides',
  },
] as const;
