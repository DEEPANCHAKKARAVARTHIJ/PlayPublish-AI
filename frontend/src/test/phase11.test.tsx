import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import { makeApi, useResource } from '../app/api'
import { parseHash } from '../app/router'
import Assets from '../pages/Assets'
import ActivityPage from '../pages/Activity'
import { mockFetch, realApp, simulatedApp } from './fixtures'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.localStorage.clear() })

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

function Probe({ appId, load }: { appId: string; load: (id: string) => Promise<string> }) {
  const resource = useResource(() => load(appId), [appId])
  return <p data-testid="probe">{resource.loading && !resource.data ? 'loading' : resource.data ?? 'empty'}</p>
}

describe('stale responses during rapid application switching', () => {
  it('never shows data loaded for a previously selected application', async () => {
    const pending: Record<string, ReturnType<typeof deferred<string>>> = {}
    const load = (id: string) => { pending[id] = deferred<string>(); return pending[id].promise }
    const { rerender } = render(<Probe appId="app-a" load={load} />)
    await act(async () => { pending['app-a'].resolve('evidence of A') })
    expect(screen.getByTestId('probe')).toHaveTextContent('evidence of A')
    rerender(<Probe appId="app-b" load={load} />)
    // Immediately after the switch the old application's data is not rendered.
    expect(screen.getByTestId('probe')).toHaveTextContent('loading')
    rerender(<Probe appId="app-c" load={load} />)
    await act(async () => { pending['app-b'].resolve('evidence of B') })
    expect(screen.getByTestId('probe')).toHaveTextContent('loading')
    await act(async () => { pending['app-c'].resolve('evidence of C') })
    expect(screen.getByTestId('probe')).toHaveTextContent('evidence of C')
  })
})

const asset = (id: string, approved: boolean) => ({
  id, kind: 'feature-graphic', sha256: id.repeat(64).slice(0, 64), size_bytes: 10, approved, integrity_valid: true,
  provenance: { origin: 'local-render', template: 'puzzle' }, findings: [], download_url: `/applications/app-real/assets/${id}/download`,
})

describe('creative asset approval controls', () => {
  it('offers exactly one approval control per asset and refreshes after approval', async () => {
    let approved = false
    const { calls } = mockFetch({
      '/applications/app-real/assets': () => [asset('a', approved)],
      '/applications/app-real/assets/a/approve': () => { approved = true; return { id: 'a' } },
      '/applications/app-real/assets/a/download': () => new Response(new Blob(['x']), { status: 200 }),
      '/applications/app-real/assets/templates': { device_readiness: { devices: [], message: 'No devices' } },
      '/applications/app-real/screenshot-scenarios': [],
      '/applications/app-real/builds': [],
      '/applications/app-real/google-play/manifests': [],
    })
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: () => undefined }))
    render(<Assets api={makeApi('csrf', () => undefined)} appId="app-real" app={realApp} apps={[realApp, simulatedApp]} reloadApps={async () => undefined} route={parseHash('#/assets?app=app-real')} />)
    const gallery = await screen.findByRole('region', { name: 'Asset gallery' })
    await waitFor(() => expect(within(gallery).getAllByRole('button', { name: /Approve/ })).toHaveLength(1))
    await waitFor(() => expect(screen.getAllByText('Approve in the gallery').length).toBeGreaterThan(0))
    expect(screen.getAllByRole('button', { name: /^Approve$/ })).toHaveLength(1)
    within(gallery).getByRole('button', { name: /Approve/ }).click()
    await waitFor(() => expect(within(gallery).queryByRole('button', { name: /Approve/ })).toBeNull())
    expect(calls.filter(call => call.path === '/applications/app-real/assets/a/approve')).toHaveLength(1)
    // The legacy panel reloaded too, so it no longer shows the asset as pending.
    await waitFor(() => expect(screen.queryByText('Approve in the gallery')).toBeNull())
  })
})

describe('activity history pagination', () => {
  it('loads older pages with the server cursor', async () => {
    const record = (id: string) => ({ id, at: '2026-12-05T10:00:00Z', category: 'build', kind: 'build', application_id: 'app-real', application: 'Real Game', summary: `record ${id}`, severity: 'info', ref: null, actor: null })
    const { calls } = mockFetch({
      '/activity?limit=100': { records: [record('one')], categories: ['build'], next_cursor: 'c1' },
      '/activity*': { records: [record('two')], categories: ['build'], next_cursor: null },
    })
    render(<ActivityPage api={makeApi('csrf', () => undefined)} appId={null} app={null} apps={[]} reloadApps={async () => undefined} route={parseHash('#/activity')} />)
    expect(await screen.findByText('record one')).toBeInTheDocument()
    screen.getByRole('button', { name: 'Load older activity' }).click()
    expect(await screen.findByText('record two')).toBeInTheDocument()
    expect(calls.some(call => call.path.includes('cursor=c1'))).toBe(true)
    expect(screen.queryByRole('button', { name: 'Load older activity' })).toBeNull()
  })
})
