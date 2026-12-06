import { useCallback, useEffect, useRef, useState } from 'react'

export type Api = (path: string, init?: RequestInit) => Promise<Response>

export const API_BASE: string = import.meta.env.VITE_API_URL ?? 'http://localhost:8000/api/v1'

const UNSAFE = new Set(['POST', 'PUT', 'PATCH', 'DELETE'])

/**
 * Authenticated fetch. The session lives in an HttpOnly cookie that scripts cannot read;
 * state-changing requests also carry the per-session CSRF token, held only in memory.
 */
export function makeApi(csrfToken: string, onUnauthorized: () => void): Api {
  return async (path, init = {}) => {
    const method = (init.method ?? 'GET').toUpperCase()
    const headers: Record<string, string> = { ...((init.headers as Record<string, string>) ?? {}) }
    if (UNSAFE.has(method)) headers['X-CSRF-Token'] = csrfToken
    const response = await fetch(`${API_BASE}${path}`, { ...init, method, headers, credentials: 'include' })
    if (response.status === 401) onUnauthorized()
    return response
  }
}

export type SessionInfo = { username: string; csrf_token: string; idle_expires_at: string; absolute_expires_at: string }

/** Restores an existing cookie session after a reload; null when signed out. */
export async function readSession(): Promise<SessionInfo | null> {
  try {
    const response = await fetch(`${API_BASE}/auth/session`, { credentials: 'include' })
    return response.ok ? (await response.json()) as SessionInfo : null
  } catch {
    return null
  }
}

/** Human-readable error from FastAPI responses, including validation arrays. */
export async function errorMessage(response: Response): Promise<string> {
  try {
    const body = await response.json()
    if (Array.isArray(body.detail)) {
      return body.detail.map((item: { msg?: string; loc?: unknown[] }) => {
        const field = Array.isArray(item.loc) ? item.loc.filter(part => part !== 'body').join('.') : ''
        return field ? `${field}: ${item.msg ?? 'invalid value'}` : item.msg ?? 'Invalid value'
      }).join('; ')
    }
    if (typeof body.detail === 'string') return body.detail
  } catch {
    // fall through to the status text
  }
  return `Request failed (${response.status}${response.statusText ? ` ${response.statusText}` : ''})`
}

export async function getJson<T>(api: Api, path: string): Promise<T> {
  const response = await api(path)
  if (!response.ok) throw new Error(await errorMessage(response))
  return response.json() as Promise<T>
}

export async function sendJson<T>(api: Api, path: string, method: string, body?: unknown, headers: Record<string, string> = {}): Promise<T> {
  const response = await api(path, {
    method,
    headers: body === undefined ? headers : { 'Content-Type': 'application/json', ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  if (!response.ok) throw new Error(await errorMessage(response))
  return response.json() as Promise<T>
}

export type Resource<T> = { data: T | null; error: string | null; loading: boolean; reload: () => Promise<void> }

function sameDeps(left: unknown[], right: unknown[]): boolean {
  return left.length === right.length && left.every((value, index) => Object.is(value, right[index]))
}

/**
 * Loads data, tracks loading/error state, ignores stale responses and optionally polls.
 * Data is tagged with the dependencies it was loaded for, so after switching application
 * the previous application's data is never rendered, not even for a single frame.
 */
export function useResource<T>(loader: (() => Promise<T>) | null, deps: unknown[], pollMs = 0): Resource<T> {
  const [state, setState] = useState<{ deps: unknown[] | null; data: T | null; error: string | null }>({ deps: null, data: null, error: null })
  const [loading, setLoading] = useState(Boolean(loader))
  const generation = useRef(0)
  const loaderRef = useRef(loader)
  loaderRef.current = loader
  const depsRef = useRef(deps)
  depsRef.current = deps

  const reload = useCallback(async () => {
    const current = loaderRef.current
    if (!current) { setLoading(false); return }
    const token = ++generation.current
    const requestedFor = depsRef.current
    setLoading(true)
    try {
      const value = await current()
      if (token === generation.current) setState({ deps: requestedFor, data: value, error: null })
    } catch (failure) {
      if (token === generation.current) setState(previous => ({ deps: requestedFor, data: sameDeps(previous.deps ?? [], requestedFor) ? previous.data : null, error: failure instanceof Error ? failure.message : 'Request failed' }))
    } finally {
      if (token === generation.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    void reload()
    if (!pollMs) return
    const timer = window.setInterval(() => { void reload() }, pollMs)
    return () => { window.clearInterval(timer); generation.current++ }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps)

  const current = state.deps !== null && sameDeps(state.deps, deps)
  return { data: current ? state.data : null, error: current ? state.error : null, loading: loading || !current && Boolean(loader), reload }
}

export async function downloadBlob(api: Api, path: string, filename: string): Promise<void> {
  const response = await api(path)
  if (!response.ok) throw new Error(await errorMessage(response))
  const url = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  URL.revokeObjectURL(url)
}
