import { useCallback, useEffect, useRef, useState } from 'react'

export type Api = (path: string, init?: RequestInit) => Promise<Response>

export const API_BASE: string = import.meta.env.VITE_API_URL ?? 'http://localhost:8000/api/v1'

/** Authenticated fetch bound to the session token. The token never leaves this module's header. */
export function makeApi(token: string, onUnauthorized: () => void): Api {
  return async (path, init = {}) => {
    const response = await fetch(`${API_BASE}${path}`, {
      ...init,
      headers: { ...(init.headers ?? {}), Authorization: `Bearer ${token}` },
    })
    if (response.status === 401) onUnauthorized()
    return response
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

/** Loads data, tracks loading/error state, ignores stale responses and optionally polls. */
export function useResource<T>(loader: (() => Promise<T>) | null, deps: unknown[], pollMs = 0): Resource<T> {
  const [data, setData] = useState<T | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(Boolean(loader))
  const generation = useRef(0)
  const loaderRef = useRef(loader)
  loaderRef.current = loader

  const reload = useCallback(async () => {
    const current = loaderRef.current
    if (!current) { setLoading(false); return }
    const token = ++generation.current
    setLoading(true)
    try {
      const value = await current()
      if (token === generation.current) { setData(value); setError(null) }
    } catch (failure) {
      if (token === generation.current) setError(failure instanceof Error ? failure.message : 'Request failed')
    } finally {
      if (token === generation.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    setData(null)
    void reload()
    if (!pollMs) return
    const timer = window.setInterval(() => { void reload() }, pollMs)
    return () => window.clearInterval(timer)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, deps)

  return { data, error, loading, reload }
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
