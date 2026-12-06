import { useEffect, useState } from 'react'

export const SECTIONS = [
  { id: 'overview', label: 'Overview' },
  { id: 'applications', label: 'Applications' },
  { id: 'workflows', label: 'Workflows' },
  { id: 'builds', label: 'Builds' },
  { id: 'listings', label: 'Store Listings' },
  { id: 'assets', label: 'Creative Assets' },
  { id: 'compliance', label: 'Compliance' },
  { id: 'publishing', label: 'Publishing' },
  { id: 'play-console', label: 'Play Console' },
  { id: 'approvals', label: 'Approvals' },
  { id: 'activity', label: 'Activity and Audit' },
  { id: 'settings', label: 'Settings' },
] as const

export type SectionId = (typeof SECTIONS)[number]['id'] | 'prepare'

export type Route = { section: SectionId; id?: string; query: URLSearchParams }

const KNOWN = new Set<string>([...SECTIONS.map(item => item.id), 'prepare'])

/** Parses deep links such as #/workflows/<run-id>?app=<application-id>. */
export function parseHash(hash: string): Route {
  const raw = hash.replace(/^#\/?/, '')
  const [path, queryString = ''] = raw.split('?')
  const [section, id] = path.split('/').filter(Boolean)
  return {
    section: (KNOWN.has(section) ? section : 'overview') as SectionId,
    id: id ? decodeURIComponent(id) : undefined,
    query: new URLSearchParams(queryString),
  }
}

export function href(section: SectionId, id?: string, query: Record<string, string | undefined> = {}): string {
  const params = new URLSearchParams()
  Object.entries(query).forEach(([key, value]) => { if (value) params.set(key, value) })
  const suffix = params.toString()
  return `#/${section}${id ? `/${encodeURIComponent(id)}` : ''}${suffix ? `?${suffix}` : ''}`
}

export function navigate(target: string): void {
  if (window.location.hash !== target) window.location.hash = target
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseHash(window.location.hash))
  useEffect(() => {
    const update = () => setRoute(parseHash(window.location.hash))
    window.addEventListener('hashchange', update)
    return () => window.removeEventListener('hashchange', update)
  }, [])
  return route
}

const APP_KEY = 'playpublish-application'

export function readStoredApplication(): string | null {
  try { return window.localStorage.getItem(APP_KEY) } catch { return null }
}

export function storeApplication(id: string | null): void {
  try {
    if (id) window.localStorage.setItem(APP_KEY, id)
    else window.localStorage.removeItem(APP_KEY)
  } catch {
    // Storage may be unavailable (private windows); context still lives in the URL.
  }
}
