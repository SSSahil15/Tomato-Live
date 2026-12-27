import { ArrowLeft, Clock } from 'lucide-react';
import { Link } from 'react-router-dom';
import { Badge } from '@/components/ui/badge';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { apiUrl } from '@/lib/apiUrl';

interface PlaceholderPageProps {
  title: string;
  phase: string;
  description: string;
  plannedItems: readonly string[];
}

export function PlaceholderPage({ title, phase, description, plannedItems }: PlaceholderPageProps) {
  return (
    <div className="mx-auto max-w-2xl py-4">
      <Card>
        <CardHeader className="space-y-3">
          <div className="flex items-center gap-2">
            <Badge variant="warning">
              <Clock className="h-3.5 w-3.5" aria-hidden="true" />
              Scheduled for {phase}
            </Badge>
          </div>
          <h1 className="text-2xl font-bold tracking-tight text-foreground">{title}</h1>
          <CardDescription className="text-sm">{description}</CardDescription>
        </CardHeader>
        <CardContent className="space-y-6">
          <div className="space-y-2">
            <CardTitle className="text-sm">Planned for {phase}</CardTitle>
            <ul className="list-inside list-disc space-y-1.5 text-sm text-muted-foreground">
              {plannedItems.map((item) => (
                <li key={item}>{item}</li>
              ))}
            </ul>
          </div>
          <div className="flex flex-wrap items-center gap-3 border-t border-border pt-4">
            <Link
              to="/"
              className="inline-flex h-9 items-center justify-center gap-2 rounded-md border border-border bg-surface px-3 text-sm font-medium text-foreground transition-colors hover:bg-surface-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <ArrowLeft className="h-4 w-4" aria-hidden="true" />
              <span>Back to Overview</span>
            </Link>
            <a
              href={apiUrl('/docs')}
              className="inline-flex h-9 items-center justify-center rounded-md px-3 text-sm font-medium text-primary hover:bg-primary-subtle focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              Open Swagger (/docs)
            </a>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
