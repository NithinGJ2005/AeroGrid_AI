'use client'

import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { api, type AuthConfig } from '@/lib/api'

interface TokenDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  onSaved: () => void
}

export function TokenDialog({ open, onOpenChange, onSaved }: TokenDialogProps) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-md">
        {open && <SignInForm onDone={(ok) => (ok && onSaved(), onOpenChange(false))} />}
      </DialogContent>
    </Dialog>
  )
}

function SignInForm({ onDone }: { onDone: (changed: boolean) => void }) {
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [authConfig, setAuthConfig] = useState<AuthConfig | null>(null)

  useEffect(() => {
    api.authConfig().then((res) => setAuthConfig(res.data)).catch(() => setAuthConfig(null))
  }, [])

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault()
    setError(null)
    setSubmitting(true)
    try {
      await api.login(username.trim(), password)
      onDone(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Sign-in failed.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <form onSubmit={handleSubmit} className="flex flex-col gap-4">
      <DialogHeader>
        <DialogTitle>Enterprise Employee Sign In</DialogTitle>
        <DialogDescription>
          Establishes an audited <code className="font-mono text-xs">HttpOnly</code> session cookie with CSRF protection.
        </DialogDescription>
      </DialogHeader>
      {error && (
        <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
          {error}
        </div>
      )}
      {authConfig?.auth_mode === 'oidc' && authConfig.oidc_login_url ? (
        <Button type="button" onClick={() => (window.location.href = authConfig.oidc_login_url!)}>
          Sign in with Corporate SSO
        </Button>
      ) : (
        <>
          <div className="flex flex-col gap-1.5">
            <label htmlFor="login-username" className="text-xs font-medium">
              Username
            </label>
            <input
              id="login-username"
              type="text"
              autoComplete="username"
              autoFocus
              required
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder="e.g. alice.employee, bob.engineer"
              className="h-9 rounded-md border bg-background px-3 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
          </div>
          <div className="flex flex-col gap-1.5">
            <label htmlFor="login-password" className="text-xs font-medium">
              Password
            </label>
            <input
              id="login-password"
              type="password"
              autoComplete="current-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="h-9 rounded-md border bg-background px-3 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring"
            />
          </div>
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => onDone(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={submitting}>
              {submitting ? 'Signing in…' : 'Sign In'}
            </Button>
          </DialogFooter>
        </>
      )}
    </form>
  )
}
