import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import PublishingWorkspace from './PublishingWorkspace'

afterEach(cleanup)

describe('Google Play publishing workspace', () => {
  it('keeps mock mode explicit and configures a backend-only connection', async () => {
    const calls: { path: string; init?: RequestInit }[] = []
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      calls.push({ path, init })
      const value = path.endsWith('/google-play/connection')
        ? { application_id: 'app-1', mode: 'mock', status: 'not_configured' }
        : path.endsWith('/store-listing') ? { drafts: [] } : []
      return new Response(JSON.stringify(value), { status: 200 })
    })
    render(<PublishingWorkspace applicationId="app-1" packageName="com.example.game" api={api} />)
    await screen.findByText(/Google Play Publishing/)
    expect(screen.getByLabelText('Mode')).toHaveValue('mock')
    fireEvent.click(screen.getByRole('button', { name: 'Save connection' }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/google-play/connection') && call.init?.method === 'PUT')).toBe(true))
    const body = JSON.parse(String(calls.find(call => call.init?.method === 'PUT')?.init?.body))
    expect(body).toEqual({ package_name: 'com.example.game', mode: 'mock', credential_reference: null })
    expect(screen.getByText(/Mock results are simulated/)).toBeInTheDocument()
  })
})
