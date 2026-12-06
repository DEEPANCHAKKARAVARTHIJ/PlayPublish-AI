import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import '@testing-library/jest-dom/vitest'
import App from '../app/App'
import type { PageContext } from '../app/App'
import { makeApi } from '../app/api'
import { parseHash } from '../app/router'
import Approvals, { CONSEQUENCES, workspaceFor } from '../pages/Approvals'
import { moveItem, provenanceLabel } from '../pages/Assets'
import type { Asset } from '../pages/Assets'
import { buildChecklist } from '../pages/Compliance'
import { CharCounter, compareListings } from '../pages/Listings'
import type { ListingContent } from '../pages/Listings'
import PrepareRelease, { buildRequest, missingPrerequisites } from '../pages/PrepareRelease'
import type { WizardState } from '../pages/PrepareRelease'
import { deriveStages } from '../pages/Publishing'
import type { PublishingJob } from '../pages/Publishing'
import WorkflowMonitor, { layout } from '../pages/WorkflowMonitor'
import type { RunDetail, Step } from '../pages/WorkflowMonitor'
import { mockFetch, realApp, simulatedApp } from './fixtures'

const overview = {
  applications: { total: 2, simulated: 1, real: 1, link: '#/applications' },
  workflows: { active: 1, completed: 3, failed: 0, waiting_approval: 1, link: '#/workflows' },
  builds: { queued: 0, running: 0, artifacts_awaiting_validation: 2, real_android_acceptance: 'unverified', link: '#/builds' },
  approvals: { workflow_pending: 2, independent_pending: 1, total: 3, link: '#/approvals' },
  compliance: { blocked_applications: 1, blockers: [{ application_id: 'app-real', application: 'Real Game', readiness: 'requires_developer_confirmation', missing: 3 }], link: '#/compliance' },
  publishing: { manifests: 0, approved_manifests: 0, verified_connections: 0, uncertain_operations: 0, blocked_package_locks: 0, live_publishing_verified: false, link: '#/publishing' },
  ai: { mode: 'mock', month: '2026-12', budget_usd: 25, reserved_usd: 0, spent_usd: 0, generations_this_month: 0, link: '#/settings' },
  workers: [{ id: 'orchestration_worker', label: 'Orchestration', state: 'running' }],
  devices: { adb_available: false, devices: [], link: '#/settings' },
  browser: { playwright_available: false, browser_binary_available: false, live_enabled: false, active_sessions: 0, link: '#/play-console' },
  recent_activity: [{ id: 'a1', at: '2026-12-05T10:00:00Z', category: 'workflow', kind: 'run_created', application_id: 'app-sim', application: 'Fixture Safari', summary: 'Release package queued in simulated mode', severity: 'info', ref: null, actor: null }],
}

function context(overrides: Partial<PageContext> = {}): PageContext {
  return {
    api: makeApi('test-token', () => undefined), appId: realApp.id, app: realApp, apps: [realApp, simulatedApp],
    reloadApps: async () => undefined, route: parseHash('#/overview'), ...overrides,
  }
}

const session = { username: 'developer', kind: 'browser', csrf_token: 'csrf-123', idle_expires_at: '2026-12-06T12:00:00Z', absolute_expires_at: '2026-12-06T20:00:00Z' }

beforeEach(() => { window.location.hash = '#/overview' })
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.sessionStorage.clear(); window.localStorage.clear() })

describe('navigation and application selection', () => {
  it('shows real overview data, navigates between workspaces and keeps application context', async () => {
    mockFetch({ '/auth/session': session, '/applications/summaries': [realApp, simulatedApp], '/overview': overview, '/applications/app-sim/orchestration/runs': [] })
    render(<App />)
    expect(await screen.findByText('Artifacts awaiting validation')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /Pending approvals/ })).toHaveAttribute('href', '#/approvals')
    const nav = screen.getByRole('navigation')
    expect(within(nav).getAllByRole('link')).toHaveLength(12)
    expect(within(nav).getByRole('link', { name: 'Overview' })).toHaveAttribute('aria-current', 'page')
    fireEvent.change(screen.getByLabelText('Application'), { target: { value: 'app-sim' } })
    await waitFor(() => expect(window.location.hash).toContain('app=app-sim'))
    expect(await screen.findByText('Simulated', { selector: '.badge' })).toBeInTheDocument()
    expect(within(nav).getByRole('link', { name: 'Workflows' })).toHaveAttribute('href', '#/workflows?app=app-sim')
    window.location.hash = '#/workflows?app=app-sim'
    expect(await screen.findByText('No workflows yet')).toBeInTheDocument()
  })

  it('signs out when the session expires', async () => {
    mockFetch({ '/auth/session': session, '/applications/summaries': new Response('{}', { status: 401 }), '/overview': overview })
    render(<App />)
    expect(await screen.findByRole('form', { name: 'Sign in' })).toBeInTheDocument()
    expect(screen.getByText('Your session ended. Sign in again.')).toBeInTheDocument()
  })

  it('uses the HttpOnly cookie session: credentials included, CSRF on writes, nothing in web storage', async () => {
    const { calls } = mockFetch({ '/auth/session': session, '/applications/summaries': [realApp], '/overview': overview, '/auth/logout': new Response(null, { status: 204 }) })
    render(<App />)
    expect(await screen.findByText('Artifacts awaiting validation')).toBeInTheDocument()
    const summaries = calls.find(call => call.path === '/applications/summaries')
    expect(summaries?.init?.credentials).toBe('include')
    expect((summaries?.init?.headers as Record<string, string>)['X-CSRF-Token']).toBeUndefined()
    expect((summaries?.init?.headers as Record<string, string>).Authorization).toBeUndefined()
    fireEvent.click(screen.getByRole('button', { name: 'Sign out' }))
    expect(await screen.findByRole('form', { name: 'Sign in' })).toBeInTheDocument()
    const logout = calls.find(call => call.path === '/auth/logout')
    expect(logout?.init?.method).toBe('POST')
    expect((logout?.init?.headers as Record<string, string>)['X-CSRF-Token']).toBe('csrf-123')
    expect(window.sessionStorage.length).toBe(0)
    expect(JSON.stringify({ ...window.localStorage })).not.toContain('csrf-123')
  })

  it('shows the sign-in form when no session cookie exists and signs in with credentials included', async () => {
    const { calls } = mockFetch({ '/auth/session': new Response('{}', { status: 401 }), '/auth/login': session, '/applications/summaries': [], '/overview': overview })
    render(<App />)
    fireEvent.change(await screen.findByLabelText('Password'), { target: { value: 'correct-password' } })
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('Artifacts awaiting validation')).toBeInTheDocument()
    expect(calls.find(call => call.path === '/auth/login')?.init?.credentials).toBe('include')
  })
})

const baseWizard: WizardState = {
  applicationId: 'app-real', executionMode: 'local', branch: '', commitSha: 'b'.repeat(40), fixtureRevision: 1, modulePath: ':app', variant: 'release',
  signingProfileId: 'profile-1', languages: ['en-US', 'es-ES'], creativeTemplate: 'puzzle', capture: 'required', apkId: '', device: 'emulator-5554',
  scenarioId: 'scenario-1', confirmPhysical: false, complianceProfile: 'families_review', track: 'internal',
}

describe('Prepare Release wizard', () => {
  it('builds the exact persistent workflow request and lists missing prerequisites', () => {
    expect(buildRequest(baseWizard)).toMatchObject({ execution_mode: 'local', commit_sha: 'b'.repeat(40), signing_profile_id: 'profile-1', listing_languages: ['en-US', 'es-ES'], gameplay_capture: 'required', capture_device_serial: 'emulator-5554', target_track: 'internal' })
    expect(buildRequest({ ...baseWizard, executionMode: 'simulated', capture: 'skip' })).not.toHaveProperty('capture_device_serial')
    const missing = missingPrerequisites(baseWizard, [{ key: 'android_build_signing', name: 'Android Build and Signing Agent', capability: { available: false, detail: 'Isolated Android build environment is not configured', missing: ['BUILD_WORKER_IMAGE'] } }], [{ id: 'profile-1', name: 'Upload', test_only: false, production_approved: false }])
    expect(missing.join(' ')).toContain('needs production approval')
    expect(missing.join(' ')).toContain('Select a verified APK')
    expect(missing.join(' ')).toContain('BUILD_WORKER_IMAGE')
  })

  it('walks through all eight steps and starts without publishing', async () => {
    const { calls } = mockFetch({
      '/applications/app-sim/signing-profiles': [], '/applications/app-sim/builds': [], '/applications/app-sim/screenshot-scenarios': [],
      '/applications/app-sim/assets/templates': { templates: [{ id: 'puzzle', name: 'Puzzle' }], device_readiness: { devices: [] } },
      '/applications/app-sim/compliance': [], '/orchestration/resources': { ai: { mode: 'mock', per_generation_limit_usd: 0.05, remaining_usd: 25 } },
      '/orchestration/agents': [{ key: 'store_listing', name: 'Store Listing and ASO Agent', capability: { available: true, detail: 'mock', missing: [] } }],
      '/applications/app-sim/orchestration/prepare-release': { id: 'run-new' },
    })
    render(<PrepareRelease {...context({ appId: simulatedApp.id, app: simulatedApp, route: parseHash('#/prepare?app=app-sim') })} />)
    expect(screen.getByRole('list', { name: 'Wizard progress' }).children).toHaveLength(8)
    expect(screen.getByLabelText(/Fixture revision/)).toBeInTheDocument()
    for (let index = 0; index < 7; index += 1) fireEvent.click(screen.getByRole('button', { name: /Next/ }))
    expect(screen.getByText(/never publishes, never sends anything for review/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Start release preparation/ }))
    await waitFor(() => expect(window.location.hash).toBe('#/workflows/run-new?app=app-sim'))
    const start = calls.find(call => call.path.endsWith('/prepare-release'))!
    expect(JSON.parse(String(start.init?.body))).toMatchObject({ execution_mode: 'simulated', gameplay_capture: 'skip', target_track: 'internal' })
    expect((start.init?.headers as Record<string, string>)['Idempotency-Key']).toMatch(/^wizard-/)
  })
})

describe('approval inbox boundaries', () => {
  const center = {
    pending: [
      { id: 'gate-1', kind: 'workflow_gate', subject_kind: 'simulated_release_manifest', subject_id: 'f'.repeat(64), fingerprint: 'f'.repeat(64), state: 'pending', summary: 'Review the package', resolution_path: null, resolvable_here: true, delegated: false, details: { simulated: true } },
      { id: 'pub-1', kind: 'external_api_mutation', subject_kind: 'publishing_operation', subject_id: 'm1:upload_aab', fingerprint: 'e'.repeat(64), state: 'pending', summary: "Approve and run 'upload_aab'", resolution_path: '/applications/app-real/google-play', resolvable_here: false, delegated: true },
    ],
    independent: [{ kind: 'release_signing', subject_id: 'p1', state: 'pending', summary: 'Signing profile awaits production approval', resolution_path: '/applications/app-real/signing-profiles/p1/approve-production', resolvable_here: false, delegated: true }],
    history: [], policy: 'never authorize external actions',
  }

  it('never offers approve-all, delegates sensitive approvals and requires acknowledgement', async () => {
    const { calls } = mockFetch({ '/applications/app-real/approvals': center, '/applications/app-real/approvals/gate-1/decision': { state: 'approved' } })
    render(<Approvals {...context({ apps: [realApp] })} />)
    expect(await screen.findByText('Review the package')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /approve all/i })).not.toBeInTheDocument()
    const publishing = screen.getByRole('article', { name: 'external api mutation approval' })
    expect(within(publishing).queryByRole('button', { name: /^Approve/ })).not.toBeInTheDocument()
    expect(within(publishing).getByRole('link', { name: 'Open owning workspace' })).toHaveAttribute('href', '#/publishing?app=app-real')
    expect(within(publishing).getByText(/Authorizes a Google Play API change/)).toBeInTheDocument()
    const gate = screen.getByRole('article', { name: 'workflow gate approval' })
    const approve = within(gate).getByRole('button', { name: 'Approve this workflow gate' })
    expect(approve).toBeDisabled()
    expect(within(gate).getByText(/never authorizes a Google Play or Play Console action/)).toBeInTheDocument()
    fireEvent.click(within(gate).getByRole('checkbox'))
    fireEvent.click(approve)
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/gate-1/decision'))).toBe(true))
    expect(JSON.parse(String(calls.find(call => call.path.endsWith('/gate-1/decision'))!.init?.body))).toEqual({ decision: 'approve', fingerprint: 'f'.repeat(64), acknowledge_no_external_authorization: true })
    expect(workspaceFor('/applications/x/signing-profiles/p/approve-production', 'x')).toBe('#/builds?app=x')
    expect(Object.keys(CONSEQUENCES)).toEqual(expect.arrayContaining(['release_signing', 'ai_generation_cost', 'store_listing', 'creative_asset', 'compliance_confirmation', 'workflow_gate', 'external_api_mutation', 'browser_action', 'edit_commit', 'manual_reconciliation']))
  })
})

const step = (key: string, state: string, extra: Partial<Step> = {}): Step => ({
  id: key, key, name: key.replace(/_/g, ' '), agent: 'quality_assurance', agent_name: 'Quality Assurance Agent', state, optional: false,
  depends_on: [], attempt_count: 1, max_attempts: 2, waiting_reason: null, missing_inputs: [], error_code: null, error_message: null,
  external: null, outputs: [], service_jobs: [], executions: [], invalidation_reason: null, retryable: state === 'failed', duration_ms: 1200,
  output_summary: null, ...extra,
})

describe('workflow monitoring', () => {
  const run: RunDetail = {
    id: 'run-1', template_name: 'Prepare release', template_key: 'publishing_dry_run', execution_mode: 'simulated', mode_description: 'Fixture', simulated: true,
    state: 'running', progress: '2 of 4', commit_sha: 'c'.repeat(40), cancel_requested: false, created_at: '2026-12-05T10:00:00Z',
    readiness: { complete: false, pending_approvals: 1, missing_inputs: [], live_eligibility_note: 'Simulated runs can never qualify for live publishing', auto_publish: false },
    steps: [
      step('resolve_commit', 'completed'),
      step('analyze_android', 'running', { depends_on: ['resolve_commit'], service_jobs: [{ id: 'j1', kind: 'analysis_job', ref_id: 'job-old', sha256: null, commit_sha: 'd'.repeat(40), simulated: false, valid: false, invalidation_reason: 'Source commit changed', details: {} }] }),
      step('build_release', 'failed', { depends_on: ['analyze_android'], error_code: 'transient_failure' }),
      step('qa_review', 'waiting_dependencies', { depends_on: ['build_release', 'analyze_android'] }),
    ],
    approvals: [], events: [], costs: [],
  }

  it('lays dependencies out left to right', () => {
    const { nodes } = layout(run.steps)
    expect(nodes.get('resolve_commit')!.x).toBeLessThan(nodes.get('analyze_android')!.x)
    expect(nodes.get('build_release')!.x).toBeLessThan(nodes.get('qa_review')!.x)
  })

  it('shows live steps, preserved job references and retry/cancel actions', async () => {
    const { calls } = mockFetch({ '/applications/app-real/orchestration/runs/run-1': run, '/applications/app-real/orchestration/runs/run-1/steps/build_release/retry': {}, '/applications/app-real/orchestration/runs/run-1/cancel': {} })
    render(<WorkflowMonitor api={makeApi('t', () => undefined)} applicationId="app-real" runId="run-1" />)
    const graph = await screen.findByRole('group', { name: 'Workflow dependency graph' })
    expect(within(graph).getAllByRole('button')).toHaveLength(4)
    expect(screen.getByText(/Simulated runs can never qualify/)).toBeInTheDocument()
    fireEvent.click(within(graph).getByRole('button', { name: /analyze android: running/ }))
    expect(await screen.findByText(/Source commit changed/)).toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: 'Retry build release' })[0])
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/steps/build_release/retry'))).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: /Cancel run/ }))
    await waitFor(() => expect(calls.some(call => call.path.endsWith('/cancel'))).toBe(true))
  })

  it('surfaces cancellation failures instead of hiding them', async () => {
    mockFetch({ '/applications/app-real/orchestration/runs/run-1': run, '/applications/app-real/orchestration/runs/run-1/cancel': new Response(JSON.stringify({ detail: 'Workflow run is already finished' }), { status: 409 }) })
    render(<WorkflowMonitor api={makeApi('t', () => undefined)} applicationId="app-real" runId="run-1" />)
    fireEvent.click(await screen.findByRole('button', { name: /Cancel run/ }))
    expect(await screen.findByText('Workflow run is already finished')).toBeInTheDocument()
  })
})

describe('listings, assets, compliance and publishing logic', () => {
  it('counts characters against store limits and compares versions', () => {
    render(<CharCounter value={'x'.repeat(31)} limit={30} />)
    expect(screen.getByText('31/30')).toHaveClass('over')
    const base: ListingContent = { title: 'Old', short_description: 'Same', full_description: 'Same', category: 'Puzzle', keywords: [], tags: [], release_notes: '', feature_highlights: [], screenshot_captions: [] }
    const rows = compareListings(base, { ...base, title: 'New' })
    expect(rows.find(row => row.field === 'title')).toMatchObject({ before: 'Old', after: 'New', changed: true })
    expect(rows.find(row => row.field === 'short_description')!.changed).toBe(false)
  })

  it('orders release assets and never labels generated canvases as gameplay', () => {
    expect(moveItem(['a', 'b', 'c'], 2, -1)).toEqual(['a', 'c', 'b'])
    expect(moveItem(['a', 'b'], 0, -1)).toEqual(['a', 'b'])
    const generated = { kind: 'phone-screenshot', provenance: { origin: 'deterministic-local-render' } } as unknown as Asset
    const captured = { kind: 'actual-gameplay-capture', provenance: { origin: 'selected-adb-device' } } as unknown as Asset
    expect(provenanceLabel(generated).label).toBe('Generated marketing graphic')
    expect(provenanceLabel(captured).label).toBe('Actual gameplay screenshot')
    expect(provenanceLabel({ kind: 'user-source', provenance: {} } as unknown as Asset).label).toBe('User artwork')
  })

  it('builds the compliance checklist strictly from server findings', () => {
    const checklist = buildChecklist({
      id: 'r', commit_sha: null, readiness: 'requires_developer_confirmation', approved_internally: false, approval_stale: false,
      readiness_details: { missing: ['Data Safety draft has not been prepared.', 'Contains ads must be confirmed.', 'Target audience requires explicit owner confirmation.'] },
      questionnaires: {}, confirmations: {}, privacy_policy: null, policy_sources: [], sdk_disclosures: [],
    })
    const byId = Object.fromEntries(checklist.map(item => [item.id, item]))
    expect(byId.data_safety.done).toBe(false)
    expect(byId.ads.done).toBe(false)
    expect(byId.audience.done).toBe(false)
    expect(byId.privacy_policy.done).toBe(false)
    expect(byId.content_rating.done).toBe(true)
  })

  it('derives publishing stages from persisted jobs, including unknown outcomes', () => {
    const job = (operation: string, state: string): PublishingJob => ({ id: operation, manifest_id: 'm', operation, state, mode: 'mock', progress: '', error_code: null, created_at: '2026-12-05T10:00:00Z' })
    const stages = deriveStages({ approved: true, required_operations: ['upload_aab', 'sync_listing', 'update_track'] }, [job('create_edit', 'completed'), job('upload_aab', 'completed'), job('sync_listing', 'unknown'), job('update_track', 'running')])
    expect(stages).toMatchObject({ prepared: 'done', approved: 'done', edit: 'done', bundle: 'done', listings: 'unknown', assets: 'not_required', track: 'active', committed: 'pending', commit_authorized: 'pending' })
    expect(deriveStages(null, []).prepared).toBe('pending')
  })
})
