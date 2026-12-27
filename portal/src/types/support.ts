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

export interface SupportAskResponse {
  order_id: string;
  question: string;
  answer: string;
  grounded: boolean;
  delay_classification: DelayClassification;
  tool_calls: SupportToolCall[];
}
