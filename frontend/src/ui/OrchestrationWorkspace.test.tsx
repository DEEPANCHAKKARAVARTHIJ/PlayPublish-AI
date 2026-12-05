import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import OrchestrationWorkspace from './OrchestrationWorkspace'

afterEach(cleanup)

const step = (key: string, name: string, state: string, extra: Record<string, unknown> = {}) => ({
  id: `step-${key}`, key, name, agent: 'quality_assurance', agent_name: 'Quality Assurance Agent', state,
  optional: false, depends_on: [], attempt_count: 1, max_attempts: 2, waiting_reason: null, missing_inputs: [],
  error_code: null, error_message: null, outputs: [], executions: [], invalidation_reason: null,
  retryable: state === 'failed', output_summary: null, ...extra,
})

const run = {
  id: 'run-1', template_key: 'publishing_dry_run', template_name: 'Perform local publishing dry run',
  execution_mode: 'simulated', mode_description: 'Deterministic fixture evidence', simulated: true,
  state: 'waiting_approval', progress: '13 of 16 steps complete', commit_sha: 'a'.repeat(40), created_at: '2026-12-05T00:00:00Z', options: {},
  readiness: { complete: false, simulated: true, ready_for_release_review: false, live_eligible: false, live_eligibility_note: 'Simulated runs can never qualify for live publishing', pending_approvals: 2, missing_inputs: [], manifest_fingerprint: 'b'.repeat(64), auto_publish: false },
  steps: [
    step('resolve_commit', 'Exact commit resolution', 'completed'),
    step('build_release', 'Release build and signing', 'completed', { depends_on: ['resolve_commit'], outputs: [{ id: 'r1', kind: 'simulated_aab', ref_id: 'c'.repeat(64), sha256: 'c'.repeat(64), commit_sha: null, simulated: true, valid: true, invalidation_reason: null, details: {} }] }),
    step('generate_creative_assets', 'Creative asset generation', 'failed', { depends_on: ['resolve_commit'], error_code: 'transient_failure' }),
    step('developer_release_approval', 'Developer release approval', 'waiting_approval', { depends_on: ['build_release'], waiting_reason: 'Developer review is required' }),
  ],
  approvals: [
    { id: 'gate-1', kind: 'workflow_gate', subject_id: 'b'.repeat(64), fingerprint: 'b'.repeat(64), state: 'pending', summary: 'Review the release package. This approval does not authorize any Google Play action.', resolution_path: null, resolvable_here: true, delegated: false },
    { id: 'listing-1', kind: 'store_listing', subject_id: 'v1', fingerprint: 'd'.repeat(64), state: 'pending', summary: 'Approve the en-US listing', resolution_path: '/applications/app-1/store-listing/versions/v1/approve', resolvable_here: false, delegated: true },
  ],
  events: [{ id: 'e1', type: 'run_created', message: 'Perform local publishing dry run queued in simulated mode', created_at: '2026-12-05T00:00:00Z' }],
  costs: [],
}

function mockApi() {
  const calls: { path: string; init?: RequestInit }[] = []
  const api = vi.fn(async (path: string, init?: RequestInit) => {
    calls.push({ path, init })
    let value: unknown = []
    if (path.endsWith('/orchestration/prepare-release')) value = { ...run, created: true }
    else if (path.endsWith('/orchestration/runs')) value = [run]
    else if (path.includes('/orchestration/runs/run-1')) value = run
    else if (path.endsWith('/approvals')) value = { pending: run.approvals, independent: [{ kind: 'release_signing', subject_id: 'p1', summary: 'Signing profile awaits production approval', resolution_path: '/applications/app-1/signing-profiles/p1/approve-production', state: 'pending', delegated: true, resolvable_here: false }], policy: 'Workflow approvals never authorize external actions.' }
    else if (path.includes('/approvals/gate-1/decision')) value = { ...run.approvals[0], state: 'approved' }
    else if (path.endsWith('/orchestration/resources')) value = { ai: { mode: 'mock', remaining_usd: 25, monthly_budget_usd: 25, workflow_estimated_usd: 0, workflow_reported_usd: 0 }, builds: { running: 0, queued: 0, orchestration_slots: 1 }, browser_sessions: { active: 0, limit: 1, live_enabled: false }, package_locks: [], disk: { orchestration: { free_mb: 5000 }, minimum_free_mb: 1024 }, devices: { adb_available: false }, workflows: { active: 1, limit: 4 } }
    else if (path.endsWith('/signing-profiles')) value = []
    return new Response(JSON.stringify(value), { status: init?.method === 'POST' && path.endsWith('prepare-release') ? 201 : 200 })
  })
  return { api, calls }
}

describe('Release orchestration workspace', () => {
  it('starts a simulated Prepare Release run and clearly marks simulated execution', async () => {
    const { api, calls } = mockApi()
    render(<OrchestrationWorkspace applicationId="app-1" api={api} />)
    fireEvent.click(await screen.findByRole('button', { name: /Prepare Release/ }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/orchestration/prepare-release'))).toBe(true))
    const request = calls.find(call => call.path.endsWith('/orchestration/prepare-release'))!
    expect(JSON.parse(String(request.init?.body))).toMatchObject({ execution_mode: 'simulated', listing_languages: ['en-US'], target_track: 'internal' })
    expect(request.init?.headers).toMatchObject({ 'Idempotency-Key': expect.stringMatching(/^ui-/) })
    expect(await screen.findByText(/SIMULATED — not real operations/)).toBeInTheDocument()
    expect(screen.getByText(/Automatic publishing: off/)).toBeInTheDocument()
    const graph = screen.getByRole('list', { name: 'Dependency graph' })
    expect(within(graph).getAllByRole('listitem')).toHaveLength(4)
    expect(screen.getByText(/SIMULATED simulated_aab/)).toBeInTheDocument()
  })

  it('separates delegated approvals from workflow gates and requires acknowledgement', async () => {
    const { api, calls } = mockApi()
    render(<OrchestrationWorkspace applicationId="app-1" api={api} />)
    const approve = await screen.findByRole('button', { name: 'Approve workflow gate' })
    expect(approve).toBeDisabled()
    expect(screen.getByText('/applications/app-1/store-listing/versions/v1/approve')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Approve store listing' })).not.toBeInTheDocument()
    expect(screen.getByText('/applications/app-1/signing-profiles/p1/approve-production')).toBeInTheDocument()
    fireEvent.click(screen.getByLabelText(/never authorizes a Google Play or Console action/))
    fireEvent.click(approve)
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/approvals/gate-1/decision'))).toBe(true))
    const decision = calls.find(call => call.path.endsWith('/approvals/gate-1/decision'))!
    expect(JSON.parse(String(decision.init?.body))).toEqual({ decision: 'approve', fingerprint: 'b'.repeat(64), acknowledge_no_external_authorization: true })
  })

  it('offers retry for failed agents and cancellation for active runs', async () => {
    const { api, calls } = mockApi()
    render(<OrchestrationWorkspace applicationId="app-1" api={api} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Retry Creative asset generation' }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/steps/generate_creative_assets/retry'))).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: /Cancel run/ }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/runs/run-1/cancel'))).toBe(true))
  })
})
