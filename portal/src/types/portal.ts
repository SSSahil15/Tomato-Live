export type Theme = 'light' | 'dark';

export interface NavItem {
  id: string;
  label: string;
  path: string;
  description: string;
  phaseBadge?: string;
}

export interface FeatureItem {
  id: string;
  title: string;
  description: string;
  endpointHint: string;
}
