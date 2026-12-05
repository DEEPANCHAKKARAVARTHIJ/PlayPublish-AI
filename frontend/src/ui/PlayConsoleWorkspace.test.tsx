import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import PlayConsoleWorkspace from './PlayConsoleWorkspace'

afterEach(cleanup)

describe('Play Console assistance workspace', () => {
  it('prepares and approves a mock registration plan without external execution', async () => {
    const calls: { path: string; init?: RequestInit }[] = []
    const profile = { id: 'profile-1', name: 'Default', selected_account_label: 'Test account', account_verified: false, state: 'ready' }
    const session = { id: 'session-1', mode: 'mock', state: 'prepared_local', package_name: 'com.example.game', account_verified: false }
    const job = { id: 'job-1', workflow_type: 'application_registration', mode: 'mock', state: 'prepared', progress: 'Prepared for review', plan_fingerprint: 'a'.repeat(64) }
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      calls.push({ path, init })
      let value: unknown = []
      if (path.endsWith('/readiness')) value = { visible_browser_available: false, live_enabled: false }
      else if (path.endsWith('/profiles') && init?.method === 'POST') value = profile
      else if (path.endsWith('/profiles')) value = [profile]
      else if (path.endsWith('/sessions') && init?.method === 'POST') value = session
      else if (path.endsWith('/sessions')) value = [session]
      else if (path.endsWith('/jobs/preview')) value = job
      else if (path.endsWith('/approve')) value = { ...job, state: 'simulated', browser_action_performed: false }
      return new Response(JSON.stringify(value), { status: path.endsWith('/preview') ? 201 : 200 })
    })

    render(<PlayConsoleWorkspace applicationId="app-1" packageName="com.example.game" api={api} />)
    await screen.findByText(/Browser readiness: not installed or unavailable/)
    fireEvent.click(screen.getByRole('button', { name: 'Create profile' }))
    await screen.findByText(/Dedicated browser profile created/)
    fireEvent.click(screen.getByRole('button', { name: 'Prepare session' }))
    await screen.findByText(/No browser or Google request was made/)
    fireEvent.change(screen.getByLabelText('Application name'), { target: { value: 'Test Game' } })
    fireEvent.click(screen.getByRole('button', { name: 'Prepare action plan' }))
    await screen.findByText(/Review the exact plan below/)
    fireEvent.click(screen.getByRole('button', { name: 'Approve exact preview' }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/approve'))).toBe(true))
    expect(screen.getByText(/Simulated locally. No browser or Google requests were made/)).toBeInTheDocument()
    const preview = calls.find(call => call.path.endsWith('/jobs/preview'))!
    expect(JSON.parse(String(preview.init?.body))).toMatchObject({ mode: 'mock', workflow_type: 'application_registration' })
    expect(calls.some(call => call.path === 'https://play.google.com/console')).toBe(false)
  })
})
