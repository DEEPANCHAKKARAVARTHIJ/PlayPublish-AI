import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, render, renderHook, screen } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import { errorMessage, makeApi } from '../app/api'
import { href, parseHash } from '../app/router'
import { applyTheme, readTheme, useTheme } from '../app/theme'
import { ErrorState, ModeBadge, StatusBadge, toneFor } from '../app/ui'
import { mockFetch } from './fixtures'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.localStorage.clear() })

describe('routing and deep links', () => {
  it('parses sections, record ids and application context', () => {
    const route = parseHash('#/workflows/run-123?app=app-real')
    expect(route.section).toBe('workflows')
    expect(route.id).toBe('run-123')
    expect(route.query.get('app')).toBe('app-real')
    expect(parseHash('#/not-a-page').section).toBe('overview')
    expect(href('builds', undefined, { app: 'app-real', empty: undefined })).toBe('#/builds?app=app-real')
    expect(href('applications', 'id with space')).toBe('#/applications/id%20with%20space')
  })
})

describe('theme persistence', () => {
  beforeEach(() => document.documentElement.removeAttribute('data-theme'))

  it('persists explicit themes and follows the system by default', () => {
    expect(readTheme()).toBe('system')
    const { result } = renderHook(() => useTheme())
    act(() => result.current[1]('dark'))
    expect(window.localStorage.getItem('playpublish-theme')).toBe('dark')
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark')
    act(() => result.current[1]('system'))
    expect(window.localStorage.getItem('playpublish-theme')).toBeNull()
    expect(document.documentElement.hasAttribute('data-theme')).toBe(false)
  })

  it('keeps independent theme controls in sync and survives unavailable storage', () => {
    const first = renderHook(() => useTheme())
    const second = renderHook(() => useTheme())
    act(() => first.result.current[1]('light'))
    expect(second.result.current[0]).toBe('light')
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked') })
    expect(readTheme()).toBe('system')
    applyTheme('dark')
    expect(document.documentElement.getAttribute('data-theme')).toBe('dark')
    vi.restoreAllMocks()
  })
})

describe('API client, errors and secret protection', () => {
  it('relies on the HttpOnly cookie and sends the CSRF token only on state-changing requests', async () => {
    const { calls, fetchMock } = mockFetch({ '/overview': { ok: true }, '/applications': { id: 'x' } })
    const unauthorized = vi.fn()
    const api = makeApi('csrf-token-123', unauthorized)
    await api('/overview')
    await api('/applications', { method: 'POST', body: '{}' })
    expect(calls[0].path).toBe('/overview')
    const [url, getInit] = fetchMock.mock.calls[0]
    expect(String(url)).not.toContain('csrf-token-123')
    expect(getInit?.credentials).toBe('include')
    expect((getInit?.headers as Record<string, string>).Authorization).toBeUndefined()
    expect((getInit?.headers as Record<string, string>)['X-CSRF-Token']).toBeUndefined()
    const postInit = fetchMock.mock.calls[1][1]
    expect((postInit?.headers as Record<string, string>)['X-CSRF-Token']).toBe('csrf-token-123')
    expect(unauthorized).not.toHaveBeenCalled()
  })

  it('signs out on 401 and formats validation errors readably', async () => {
    mockFetch({ '/overview': new Response('{}', { status: 401 }) })
    const unauthorized = vi.fn()
    await makeApi('t', unauthorized)('/overview')
    expect(unauthorized).toHaveBeenCalled()
    const message = await errorMessage(new Response(JSON.stringify({ detail: [{ loc: ['body', 'listing_languages'], msg: 'too short' }] }), { status: 422 }))
    expect(message).toBe('listing_languages: too short')
    expect(await errorMessage(new Response('not json', { status: 500, statusText: 'Server Error' }))).toBe('Request failed (500 Server Error)')
  })

  it('offers recovery from errors', () => {
    const retry = vi.fn()
    render(<ErrorState message="Backend unavailable" onRetry={retry} />)
    expect(screen.getByRole('alert')).toHaveTextContent('Backend unavailable')
    screen.getByRole('button', { name: /Retry/ }).click()
    expect(retry).toHaveBeenCalled()
  })
})

describe('status and mode visibility', () => {
  it('distinguishes simulated from actual execution', () => {
    render(<><ModeBadge simulated /><ModeBadge simulated={false} mode="live_preparation" /><StatusBadge state="unknown_external_outcome" /></>)
    expect(screen.getByText('Simulated')).toHaveClass('tone-simulated')
    expect(screen.getByText('Actual · live preparation')).toHaveClass('tone-info')
    expect(screen.getByText('unknown external outcome')).toHaveClass('tone-danger')
    expect(toneFor('waiting_approval')).toBe('warning')
  })
})
