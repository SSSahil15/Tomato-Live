import { LogIn, UserCheck } from 'lucide-react';
import { useRef, useState } from 'react';
import { AuthDialog } from '@/components/AuthDialog';
import { Button } from '@/components/ui/button';
import { useAuth } from '@/context/AuthContext';

export function AuthHeaderControl() {
  const { user, isAuthenticated } = useAuth();
  const [dialogOpen, setDialogOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement | null>(null);

  return (
    <>
      <Button
        ref={triggerRef}
        variant={isAuthenticated ? 'outline' : 'default'}
        size="sm"
        onClick={() => setDialogOpen(true)}
        aria-haspopup="dialog"
        aria-expanded={dialogOpen}
      >
        {isAuthenticated && user ? (
          <>
            <UserCheck className="h-4 w-4 text-primary" aria-hidden="true" />
            <span className="max-w-[120px] truncate">{user.name}</span>
            <span className="hidden rounded bg-primary-subtle px-1.5 py-0.5 text-[10px] font-semibold uppercase text-primary md:inline">
              {user.role}
            </span>
          </>
        ) : (
          <>
            <LogIn className="h-4 w-4" aria-hidden="true" />
            <span>Sign in</span>
          </>
        )}
      </Button>
      <AuthDialog open={dialogOpen} onClose={() => setDialogOpen(false)} returnFocusRef={triggerRef} />
    </>
  );
}
