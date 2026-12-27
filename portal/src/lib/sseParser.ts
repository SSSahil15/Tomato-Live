export interface ParsedSseFrame {
  type: 'event' | 'comment';
  event: string;
  data: string;
  comment?: string;
}

/**
 * Incremental Server-Sent Events (SSE) parser supporting:
 * - LF and CRLF line endings
 * - Multiline `data:` fields joined with `\n`
 * - `event:` field names
 * - Comment/heartbeat lines starting with `:`
 */
export class SseParser {
  private buffer = '';
  private currentEvent = 'message';
  private dataLines: string[] = [];

  push(chunk: string): ParsedSseFrame[] {
    this.buffer += chunk;
    const frames: ParsedSseFrame[] = [];

    while (true) {
      const nlIndex = this.buffer.indexOf('\n');
      if (nlIndex === -1) {
        break;
      }

      let line = this.buffer.slice(0, nlIndex);
      this.buffer = this.buffer.slice(nlIndex + 1);
      if (line.endsWith('\r')) {
        line = line.slice(0, -1);
      }

      if (line === '') {
        if (this.dataLines.length > 0) {
          frames.push({
            type: 'event',
            event: this.currentEvent,
            data: this.dataLines.join('\n'),
          });
        }
        this.currentEvent = 'message';
        this.dataLines = [];
        continue;
      }

      if (line.startsWith(':')) {
        frames.push({
          type: 'comment',
          event: 'comment',
          data: '',
          comment: line.slice(1).trim(),
        });
        continue;
      }

      const colonIndex = line.indexOf(':');
      const field = colonIndex === -1 ? line : line.slice(0, colonIndex);
      let value = colonIndex === -1 ? '' : line.slice(colonIndex + 1);
      if (value.startsWith(' ')) {
        value = value.slice(1);
      }

      if (field === 'event') {
        this.currentEvent = value || 'message';
      } else if (field === 'data') {
        this.dataLines.push(value);
      }
      // `id:` and `retry:` fields are intentionally ignored here as app uses custom backoff.
    }

    return frames;
  }

  flush(): ParsedSseFrame[] {
    if (this.dataLines.length === 0) {
      this.currentEvent = 'message';
      return [];
    }
    const frame: ParsedSseFrame = {
      type: 'event',
      event: this.currentEvent,
      data: this.dataLines.join('\n'),
    };
    this.currentEvent = 'message';
    this.dataLines = [];
    return [frame];
  }
}
