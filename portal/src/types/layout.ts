import type { BackendHealthSnapshot } from '@/types/health';
import type { Theme } from '@/types/portal';

export interface PortalOutletContext {
  theme: Theme;
  health: BackendHealthSnapshot;
}
