import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import ComplianceWorkspace from './ComplianceWorkspace'

afterEach(cleanup)

const report = {
  id: 'report-1', application_id: 'app-1', readiness: 'requires_evidence', commit_sha: null,
  build_artifact_sha256: null, analysis_report_id: null, evidence_fingerprint: 'a'.repeat(64),
  readiness_details: { missing: ['No Android analysis evidence is bound.'], internal_approval_is_not_play_approval: true },
  approval_stale: false, approved_internally: false,
  evidence: [{ category: 'data_collection', value: 'unknown', source_file: null, evidence: 'Runtime data practices are not established.', confidence: 'low', verification_status: 'unknown' }],
  confirmations: {}, questionnaires: { data_safety: { collection: null, sharing: null }, target_audience: { intended_age_groups: null, owner_confirmed: false }, content_rating: {}, app_access: {} },
  privacy_policy: null, policy_sources: [], created_at: new Date().toISOString(),
}

describe('compliance workspace', () => {
  it('keeps data practices unknown and creates an evidence-bound draft', async () => {
    const calls: { path: string; init?: RequestInit }[] = []
    const api = vi.fn(async (path: string, init?: RequestInit) => {
      calls.push({ path, init })
      const value = path.endsWith('/compliance') && init?.method === 'POST' ? report : []
      return new Response(JSON.stringify(value), { status: 201, headers: { 'Content-Type': 'application/json' } })
    })
    render(<ComplianceWorkspace applicationId="app-1" api={api} />)
    fireEvent.click(screen.getByRole('button', { name: /Create compliance draft/i }))
    await screen.findByText('Android evidence')
    expect(screen.getByText(/Absence of detected SDKs/)).toBeInTheDocument()
    expect(screen.getByText('unknown')).toBeInTheDocument()
    expect(screen.queryByText('No data collected')).not.toBeInTheDocument()
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/compliance') && call.init?.method === 'POST')).toBe(true))
  })
})

