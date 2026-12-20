import type { ChatResponse, McpTool, MessageError, Session } from './types'

/**
 * Same-origin intranet gateway base (proxied through Nginx `/api/v1/*` -> FastAPI).
 * Uses HttpOnly session cookies + X-CSRF-Token header rather than localStorage/sessionStorage tokens.
 */
const API_BASE = (process.env.NEXT_PUBLIC_INTRANET_API_BASE ?? '').replace(/\/$/, '')

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public correlationId?: string,
  ) {
    super(message)
    this.name = 'ApiError'
  }
}

function readCookie(name: string): string | null {
  if (typeof document === 'undefined') return null
  const prefix = `${name}=`
  for (const part of document.cookie.split(';')) {
    const trimmed = part.trim()
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length))
    }
  }
  return null
}

/** Kept as no-op shims for callers migrating away from manual bearer tokens. */
export function getAuthToken(): string | null {
  return null
}

export function setAuthToken(_token: string | null) {
  // Sessions are managed via HttpOnly cookies issued by /api/v1/auth/login.
}

export interface Timed<T> {
  data: T
  latencyMs: number
  correlationId: string
}

export interface AuthConfig {
  auth_mode: 'local' | 'oidc' | 'development'
  oidc_login_url?: string | null
}

export interface UiSummary {
  documents: { authorized_count: number; authorized_chunks: number }
  mcp_tools: string[]
  sql_templates: string[]
  clearance_level: number
  department_code: string | null
  roles: string[]
}

export interface StreamEvent {
  event: string
  data: Record<string, unknown>
}

function newCorrelationId() {
  return `cor_${crypto.randomUUID().replace(/-/g, '').slice(0, 12)}`
}

async function request<T>(path: string, init: RequestInit = {}): Promise<Timed<T>> {
  const correlationId = newCorrelationId()
  const method = (init.method ?? 'GET').toUpperCase()
  const headers = new Headers(init.headers)
  headers.set('Accept', 'application/json')
  headers.set('X-Correlation-ID', correlationId)
  if (init.body) headers.set('Content-Type', 'application/json')
  if (['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
    const csrf = readCookie('assistant_csrf')
    if (csrf) headers.set('X-CSRF-Token', csrf)
  }

  const started = performance.now()
  let res: Response
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers,
      credentials: 'include',
      cache: 'no-store',
    })
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError') throw err
    throw new ApiError(503, 'Unable to reach the local inference gateway.', correlationId)
  }
  const latencyMs = Math.round(performance.now() - started)
  const serverCorrelation = res.headers.get('x-correlation-id') ?? correlationId

  if (!res.ok) {
    let detail = res.statusText
    try {
      const body = await res.json()
      detail = body?.detail ?? body?.message ?? detail
    } catch {}
    throw new ApiError(res.status, String(detail), serverCorrelation)
  }

  return { data: (await res.json()) as T, latencyMs, correlationId: serverCorrelation }
}

export async function streamChat(
  message: string,
  onEvent: (ev: StreamEvent) => void,
  signal?: AbortSignal,
  conversationId?: string,
): Promise<void> {
  const headers = new Headers({
    'Content-Type': 'application/json',
    Accept: 'text/event-stream',
    'X-Correlation-ID': newCorrelationId(),
  })
  const csrf = readCookie('assistant_csrf')
  if (csrf) headers.set('X-CSRF-Token', csrf)

  const res = await fetch(`${API_BASE}/api/v1/chat/stream`, {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify(conversationId ? { message, conversation_id: conversationId } : { message }),
    signal,
  })
  if (!res.ok || !res.body) {
    throw new ApiError(res.status, res.statusText || 'Streaming endpoint unavailable')
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    let splitIdx = buffer.indexOf('\n\n')
    while (splitIdx !== -1) {
      const frame = buffer.slice(0, splitIdx)
      buffer = buffer.slice(splitIdx + 2)
      let eventName = 'message'
      let dataLine = ''
      for (const line of frame.split('\n')) {
        if (line.startsWith('event:')) eventName = line.slice(6).trim()
        else if (line.startsWith('data:')) dataLine += line.slice(5).trim()
      }
      if (dataLine) {
        try {
          onEvent({ event: eventName, data: JSON.parse(dataLine) as Record<string, unknown> })
        } catch {
          onEvent({ event: eventName, data: { text: dataLine } })
        }
      }
      splitIdx = buffer.indexOf('\n\n')
    }
  }
}

export const api = {
  chat: (message: string, signal?: AbortSignal) =>
    request<ChatResponse>('/api/v1/chat', {
      method: 'POST',
      body: JSON.stringify({ message }),
      signal,
    }),
  streamChat,
  session: () => request<Session>('/api/v1/auth/me'),
  authConfig: () => request<AuthConfig>('/api/v1/auth/config'),
  login: (username: string, password: string) =>
    request<Record<string, unknown>>('/api/v1/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  logout: () => request<Record<string, unknown>>('/api/v1/auth/logout', { method: 'POST' }),
  uiSummary: () => request<UiSummary>('/api/v1/ui/summary'),
  tools: () => request<McpTool[] | { tools: McpTool[] }>('/api/v1/mcp/tools'),
  auditEvents: (limit = 50) => request<{ events: Record<string, unknown>[] }>(`/api/v1/admin/audit-events?limit=${limit}`),
}

export function describeApiError(err: unknown): MessageError {
  const status = err instanceof ApiError ? err.status : 500
  switch (status) {
    case 401:
      return {
        status,
        title: 'Authentication required',
        message: 'Your intranet session has expired. Sign in to continue.',
      }
    case 403:
      return {
        status,
        title: 'Permission Denied',
        message: 'Missing role for this document/database.',
      }
    case 429:
      return {
        status,
        title: 'Internal queue busy',
        message: 'Local GPU at capacity, retry in 5s.',
      }
    case 503:
      return {
        status,
        title: 'Service unavailable',
        message: 'Local inference service offline.',
      }
    default:
      return {
        status,
        title: 'Unexpected error',
        message: err instanceof Error ? err.message : 'The request could not be completed.',
      }
  }
}
