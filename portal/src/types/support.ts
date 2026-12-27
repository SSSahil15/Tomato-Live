export interface SupportToolCall {
  tool: string;
  arguments: Record<string, unknown>;
  result: Record<string, unknown>;
}

export interface DelayClassification {
  is_delayed: boolean;
  primary_reason: string;
  reasons: string[];
  severity: 'none' | 'low' | 'medium' | 'high';
  elapsed_seconds: number;
  details: Record<string, unknown>;
}

export interface SupportHistoryMessage {
  role: 'user' | 'assistant';
  content: string;
}

export interface SupportAskResponse {
  order_id: string;
  question: string;
  answer: string;
  grounded: boolean;
  provider?: string;
  model?: string | null;
  fallback_used?: boolean;
  fallback_reason?: string | null;
  delay_classification: DelayClassification;
  tool_calls: SupportToolCall[];
}
