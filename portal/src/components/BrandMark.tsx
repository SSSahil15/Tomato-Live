import { cn } from '@/lib/utils';

interface BrandMarkProps {
  className?: string;
  compact?: boolean;
}

export function BrandMark({ className, compact = false }: BrandMarkProps) {
  return (
    <div className={cn('inline-flex items-center gap-2.5', className)}>
      <span
        aria-hidden="true"
        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-primary text-primary-foreground"
      >
        <svg viewBox="0 0 24 24" className="h-5 w-5" fill="none" stroke="currentColor" strokeWidth="2">
          <path d="M12 4.5c1.5-1.5 3.5-1.5 4.5-.5" strokeLinecap="round" />
          <path d="M12 4.5c-1.5-1.5-3.5-1.5-4.5-.5" strokeLinecap="round" />
          <circle cx="12" cy="13" r="7.5" fill="currentColor" fillOpacity="0.16" />
          <path d="M8.5 13h7" strokeLinecap="round" />
          <path d="M12 9.5v7" strokeLinecap="round" />
        </svg>
      </span>
      {!compact && (
        <span className="flex flex-col leading-none">
          <span className="text-sm font-semibold tracking-tight text-foreground">Tomato Live</span>
          <span className="mt-0.5 text-[11px] font-medium text-muted-foreground">Developer Platform</span>
        </span>
      )}
    </div>
  );
}
