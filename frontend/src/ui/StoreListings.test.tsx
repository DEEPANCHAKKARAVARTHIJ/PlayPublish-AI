import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import { StoreListings } from './StoreListings'

afterEach(cleanup)

const content = {
  title: 'Animal Safari', short_description: 'Listen and learn', full_description: 'Match animal sounds.',
  category: 'Unknown — choose a Play category', keywords: ['animals'], tags: [], release_notes: 'Draft',
  feature_highlights: [], screenshot_captions: [], localization_draft: {},
}
const version = {
  id: 'version-1', version_number: 1, locale: 'en-US', content, approved: false,
  source_commit_sha: 'a'.repeat(40), content_sha256: 'b'.repeat(64), created_at: new Date().toISOString(),
  findings: [{ severity: 'warning', code: 'category_review', message: 'Select a Play category.' }],
}
const facts = {
  application_name: { value: 'Animal Safari', status: 'verified', evidence: 'strings.xml' },
  controls: { value: null, status: 'unknown' },
}

function apiMock(overrides: Record<string, (init?: RequestInit) => unknown> = {}) {
  const calls: { path: string; init?: RequestInit }[] = []
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    calls.push({ path, init })
    let result: unknown = {}
    if (path.endsWith('/profile') && init?.method === 'PUT') result = { facts }
    else if (path.endsWith('/profile')) result = { facts }
    else if (path.endsWith('/store-listing')) result = { drafts: [{ versions: [version] }], mode: 'mock', model: 'mock', spent_usd: 0, monthly_budget_usd: 5, jobs: [] }
    else if (path.endsWith('/export')) result = { version, application_id: 'app-1' }
    else if (path.endsWith('/approve')) result = { ...version, approved: true }
    else if (path.endsWith('/new-version')) result = { ...version, id: 'version-2', version_number: 2, content: JSON.parse(String(init?.body)) }
    else if (path.includes('/versions/') && init?.method === 'PUT') {
      result = { ...version, content: JSON.parse(String(init.body)), content_sha256: 'c'.repeat(64) }
    }
    if (overrides[path]) result = overrides[path](init)
    return new Response(JSON.stringify(result), { status: 200, headers: { 'Content-Type': 'application/json' } })
  })
  return { api, calls }
}

describe('store listing workspace', () => {
  it('saves only edited user facts and leaves analyzer-verified fields locked', async () => {
    const { api, calls } = apiMock()
    render(<StoreListings applicationId="app-1" api={api} />)
    await screen.findByText('Game information')
    expect(screen.getAllByDisplayValue('Animal Safari')[0]).toBeDisabled()
    fireEvent.change(screen.getAllByPlaceholderText(/enter a value/)[3], { target: { value: 'Tap the matching animal' } })
    const labels = Array.from(document.querySelectorAll('.listing-facts label'))
    fireEvent.change(labels[3].querySelector('select')!, { target: { value: 'user_confirmed' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save game information' }))
    await waitFor(() => expect(calls.some(call => call.init?.method === 'PUT' && call.path.endsWith('/profile'))).toBe(true))
    const payload = JSON.parse(String(calls.find(call => call.init?.method === 'PUT' && call.path.endsWith('/profile'))?.init?.body))
    expect(Object.keys(payload.facts)).toEqual(['controls'])
    expect(payload.facts.controls.status).toBe('user_confirmed')
  })

  it('blocks approval of dirty edits, then acknowledges warnings and approves the saved hash', async () => {
    const { api, calls } = apiMock()
    render(<StoreListings applicationId="app-1" api={api} />)
    await screen.findByText('Listing preview and editor')
    const title = screen.getAllByRole('textbox')[12]
    fireEvent.change(title, { target: { value: 'Safari Sounds' } })
    expect(screen.getByRole('button', { name: 'Approve draft' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: 'Save edits' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Approve draft' })).toBeDisabled())
    fireEvent.click(screen.getByRole('checkbox', { name: 'I reviewed the validation warnings' }))
    fireEvent.click(screen.getByRole('button', { name: 'Approve draft' }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/approve'))).toBe(true))
    const approval = calls.find(call => call.path.endsWith('/approve'))!
    expect(JSON.parse(String(approval.init?.body))).toEqual({ content_sha256: 'c'.repeat(64), acknowledge_warnings: true })
  })

  it('exports the selected version and its exact source commit', async () => {
    const { api, calls } = apiMock()
    vi.stubGlobal('URL', { ...URL, createObjectURL: vi.fn(() => 'blob:test'), revokeObjectURL: vi.fn() })
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    render(<StoreListings applicationId="app-1" api={api} />)
    await screen.findByText('Game information')
    fireEvent.click(screen.getByRole('button', { name: 'Export JSON' }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/export'))).toBe(true))
    expect(calls.find(call => call.path.endsWith('/export'))?.path).toContain(version.id)
    vi.unstubAllGlobals()
  })

  it('creates a separate editable version from an approved version', async () => {
    const { api, calls } = apiMock()
    render(<StoreListings applicationId="app-1" api={api} />)
    await screen.findByText('Listing preview and editor')
    fireEvent.click(screen.getByRole('checkbox', { name: 'I reviewed the validation warnings' }))
    fireEvent.click(screen.getByRole('button', { name: 'Approve draft' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Create new version' })).toBeInTheDocument())
    fireEvent.change(screen.getAllByRole('textbox')[12], { target: { value: 'New title' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create new version' }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/new-version'))).toBe(true))
    expect(await screen.findByText('New editable listing version created from the selected version.')).toBeInTheDocument()
  })

  it('does not offer non-English mock output as a translation', async () => {
    const { api } = apiMock()
    render(<StoreListings applicationId="app-1" api={api} />)
    await screen.findByText('Game information')
    expect(screen.getByRole('option', { name: 'Hindi (India)' })).toBeDisabled()
    expect(screen.getByRole('option', { name: 'Tamil (India)' })).toBeDisabled()
    expect(screen.getByText('Mock drafts are English only. Select an OpenAI provider to draft other locales.')).toBeInTheDocument()
  })
})
