import { vi } from 'vitest'
import type { AppSummary } from '../app/types'

export const realApp: AppSummary = {
  id: 'app-real', name: 'Real Game', simulated: false, repository_url: 'https://github.com/example/real-game', repository_validated: true,
  package_name: 'com.example.real', current_commit: 'a'.repeat(40), version_code: '7', version_name: '1.2.0', icon_asset_id: null,
  analysis: { status: 'completed' }, build: { status: 'completed', variant: 'Release', commit_sha: 'a'.repeat(40) },
  listing: { status: 'approved', locale: 'en-US' }, assets: { approved: 1, total: 2 }, compliance: { status: 'requires_developer_confirmation', missing: 3 },
  publishing: { connection: 'not_configured', mode: 'mock', manifest_id: null }, release_readiness: 'in_preparation',
  latest_workflow: null, created_at: '2026-12-05T10:00:00Z',
}

export const simulatedApp: AppSummary = {
  ...realApp, id: 'app-sim', name: 'Fixture Safari', simulated: true, package_name: 'com.playpublish.fixture.fixturesafari',
  release_readiness: 'simulation_complete', compliance: { status: 'not_started', missing: null },
}

export type RouteHandler = (init?: RequestInit) => unknown | Response

/** Fetch mock keyed by path without the API base: exact path, then path without query, then `prefix*`. */
export function mockFetch(routes: Record<string, RouteHandler | unknown>) {
  const calls: { path: string; init?: RequestInit }[] = []
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const path = url.replace(/^https?:\/\/[^/]+\/api\/v1/, '')
    calls.push({ path, init })
    const bare = path.split('?')[0]
    const key = [path, bare].find(candidate => candidate in routes)
      ?? Object.keys(routes).filter(prefix => prefix.endsWith('*') && path.startsWith(prefix.slice(0, -1))).sort((x, y) => y.length - x.length)[0]
    if (!key) return new Response(JSON.stringify({ detail: `No mock for ${path}` }), { status: 404 })
    const handler = routes[key]
    const value = typeof handler === 'function' ? (handler as RouteHandler)(init) : handler
    if (value instanceof Response) return value
    return new Response(JSON.stringify(value), { status: 200, headers: { 'Content-Type': 'application/json' } })
  })
  vi.stubGlobal('fetch', fetchMock)
  return { calls, fetchMock }
}
