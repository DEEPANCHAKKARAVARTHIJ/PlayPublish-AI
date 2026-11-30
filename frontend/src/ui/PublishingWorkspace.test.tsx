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

  it('requires reviewing an exact preview before recording approval', async () => {
    const calls: { path: string; init?: RequestInit }[] = []
    const manifest = { id: 'manifest-1', package_name: 'com.example.game', commit_sha: 'a'.repeat(40), version_code: 3, version_name: '1.2.0', track: 'internal', fingerprint: 'b'.repeat(64), approved: false, created_at: '2026-11-30T00:00:00Z' }
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      calls.push({ path, init })
      let value: unknown = []
      if (path.endsWith('/google-play/connection')) value = { application_id: 'app-1', mode: 'mock', status: 'not_configured' }
      else if (path.endsWith('/google-play/manifests')) value = [manifest]
      else if (path.endsWith('/google-play/manifests/manifest-1')) value = { ...manifest, manifest: { package_name: manifest.package_name, track: manifest.track }, state: 'prepared' }
      else if (path.endsWith('/approval-preview')) value = { fingerprint: 'c'.repeat(64), external_change_preview: { action: 'create_edit', mode: 'mock', package_name: manifest.package_name } }
      else if (path.endsWith('/approve')) value = { status: 'approved' }
      else if (path.endsWith('/store-listing')) value = { drafts: [] }
      return new Response(JSON.stringify(value), { status: 200 })
    })

    render(<PublishingWorkspace applicationId="app-1" packageName="com.example.game" api={api} />)
    await screen.findByText(/Google Play Publishing/)
    fireEvent.change(screen.getByLabelText('Release manifest'), { target: { value: 'manifest-1' } })
    await screen.findByText(/prepared · fingerprint/)
    fireEvent.click(screen.getByRole('button', { name: 'Preview exact approval' }))
    await screen.findByText(/Confirming records approval only/)
    expect(calls.some(call => call.path.endsWith('/approve'))).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Confirm displayed approval' }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/approve'))).toBe(true))
    const approvalCall = calls.find(call => call.path.endsWith('/approve'))!
    expect(JSON.parse(String(approvalCall.init?.body))).toMatchObject({
      action: 'create_edit', mode: 'mock', fingerprint: 'c'.repeat(64), acknowledge_action: true, developer_authorized: true,
    })
    expect(screen.queryByRole('button', { name: /send for review/i })).not.toBeInTheDocument()
  })
})
