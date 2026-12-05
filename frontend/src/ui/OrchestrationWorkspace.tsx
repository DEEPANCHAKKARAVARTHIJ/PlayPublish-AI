import { useEffect, useMemo, useState } from 'react'
import { AlertCircle, CheckCircle2, GitBranch, Play, RefreshCw, ShieldCheck, Square, Download } from 'lucide-react'

type Api = (path: string, init?: RequestInit) => Promise<Response>
type Props = { applicationId: string; api: Api }
type Ref = { id: string; kind: string; ref_id: string; sha256: string | null; commit_sha: string | null; simulated: boolean; valid: boolean; invalidation_reason: string | null; details: Record<string, unknown> }
type Execution = { attempt: number; outcome: string; worker_id: string; error_code: string | null; duration_ms: number | null }
type Step = { id: string; key: string; name: string; agent: string; agent_name: string; state: string; optional: boolean; depends_on: string[]; attempt_count: number; max_attempts: number; waiting_reason: string | null; missing_inputs: string[]; error_code: string | null; error_message: string | null; outputs: Ref[]; executions: Execution[]; invalidation_reason: string | null; retryable: boolean; output_summary: Record<string, unknown> | null }
type Approval = { id: string; run_id?: string; kind: string; subject_kind?: string; subject_id: string; fingerprint?: string | null; state: string; summary: string; resolution_path: string | null; resolvable_here: boolean; delegated: boolean }
type Readiness = { complete: boolean; simulated: boolean; ready_for_release_review: boolean; live_eligible: boolean | null; live_eligibility_note: string; pending_approvals: number; missing_inputs: { step: string; inputs: (string | null)[] }[]; manifest_fingerprint: string | null; auto_publish: boolean }
type Run = { id: string; template_key: string; template_name: string; execution_mode: string; mode_description: string; simulated: boolean; state: string; progress: string; commit_sha: string | null; readiness: Readiness | null; created_at: string; options: Record<string, unknown>; steps?: Step[]; approvals?: Approval[]; events?: { id: string; type: string; message: string; created_at: string }[]; costs?: { operation: string; estimated_usd: number; reported_usd: number | null; state: string; model: string }[] }
type Center = { pending: Approval[]; independent: Approval[]; policy: string }
type Resources = { ai: { mode: string; remaining_usd: number; monthly_budget_usd: number; workflow_estimated_usd: number; workflow_reported_usd: number }; builds: { running: number; queued: number; orchestration_slots: number }; browser_sessions: { active: number; limit: number; live_enabled: boolean }; package_locks: { package_name: string; owner_kind: string; state: string }[]; disk: { orchestration: { free_mb: number | null }; minimum_free_mb: number }; devices: { adb_available: boolean }; workflows: { active: number; limit: number } }
type SigningProfile = { id: string; name: string; test_only: boolean; production_approved: boolean }

const LOCALES = ['en-US', 'en-GB', 'hi-IN', 'ta-IN', 'es-ES', 'fr-FR']
const TEMPLATES = ['clean-gameplay-showcase', 'minimal-arcade', 'colorful-casual', 'educational', 'neon-arcade', 'puzzle']
const MODES: Record<string, string> = {
  simulated: 'Simulated: deterministic fixture evidence and simulated artifacts. No network, GitHub, Docker, Google or paid AI request.',
  local: 'Local: real analysis, isolated builds, assets, compliance and publishing dry-run checks. No Google Play mutation.',
  live_preparation: 'Live preparation: prepares (never executes) an internal-testing release. Each Google action keeps its own approval.',
}
const ACTIVE = new Set(['queued', 'running', 'waiting_dependencies', 'waiting_developer_input', 'waiting_approval', 'blocked', 'unknown_external_outcome'])

async function detail(response: Response): Promise<string> {
  try {
    const body = await response.json()
    if (Array.isArray(body.detail)) return body.detail.map((item: { msg?: string }) => item.msg ?? 'Invalid value').join('; ')
    return typeof body.detail === 'string' ? body.detail : 'Request failed'
  } catch { return 'Request failed' }
}

function levels(steps: Step[]): Step[][] {
  const depth = new Map<string, number>()
  const byKey = new Map(steps.map(step => [step.key, step]))
  const resolve = (key: string, seen: Set<string> = new Set()): number => {
    if (depth.has(key)) return depth.get(key)!
    if (seen.has(key)) return 0
    seen.add(key)
    const step = byKey.get(key)
    const value = step && step.depends_on.length ? Math.max(...step.depends_on.map(dep => resolve(dep, seen))) + 1 : 0
    depth.set(key, value)
    return value
  }
  steps.forEach(step => resolve(step.key))
  const columns: Step[][] = []
  steps.forEach(step => { const level = depth.get(step.key) ?? 0; (columns[level] ??= []).push(step) })
  return columns
}

const label = (state: string) => state.replace(/_/g, ' ')

export default function OrchestrationWorkspace({ applicationId, api }: Props) {
  const base = `/applications/${applicationId}`
  const [runs, setRuns] = useState<Run[]>([])
  const [run, setRun] = useState<Run | null>(null)
  const [center, setCenter] = useState<Center | null>(null)
  const [resources, setResources] = useState<Resources | null>(null)
  const [profiles, setProfiles] = useState<SigningProfile[]>([])
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [acknowledged, setAcknowledged] = useState(false)
  const [form, setForm] = useState({ execution_mode: 'simulated', branch: '', commit_sha: '', module_path: ':app', variant: 'release', signing_profile_id: '', listing_languages: ['en-US'], creative_template: 'clean-gameplay-showcase', compliance_profile: 'evidence_bound_default', target_track: 'internal' })

  async function loadRun(id: string) {
    const response = await api(`${base}/orchestration/runs/${id}`)
    if (response.ok) setRun(await response.json())
  }

  async function refresh(selectId?: string) {
    const [runResponse, centerResponse, resourceResponse, profileResponse] = await Promise.all([
      api(`${base}/orchestration/runs`), api(`${base}/approvals`), api('/orchestration/resources'), api(`${base}/signing-profiles`),
    ])
    if (runResponse.ok) {
      const list: Run[] = await runResponse.json()
      setRuns(list)
      const target = selectId ?? run?.id ?? list[0]?.id
      if (target) await loadRun(target)
    }
    if (centerResponse.ok) setCenter(await centerResponse.json())
    if (resourceResponse.ok) setResources(await resourceResponse.json())
    if (profileResponse.ok) setProfiles(await profileResponse.json())
  }

  useEffect(() => { setRun(null); void refresh() }, [applicationId])
  useEffect(() => {
    if (!run || !ACTIVE.has(run.state)) return
    const timer = window.setInterval(() => { void loadRun(run.id) }, 4000)
    return () => window.clearInterval(timer)
  }, [run?.id, run?.state])

  async function act(path: string, init: RequestInit, success: string) {
    setBusy(true); setMessage('')
    try {
      const response = await api(path, init)
      if (!response.ok) throw new Error(await detail(response))
      setMessage(success)
      return await response.json()
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Request failed'); return null } finally { setBusy(false) }
  }

  async function prepareRelease() {
    const body: Record<string, unknown> = { ...form }
    for (const key of ['branch', 'commit_sha', 'signing_profile_id']) if (!body[key]) delete body[key]
    const created = await act(`${base}/orchestration/prepare-release`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': `ui-${crypto.randomUUID()}` }, body: JSON.stringify(body) }, 'Release preparation started. Safe local steps run automatically; nothing is published.')
    if (created) { setRun(created); await refresh(created.id) }
  }

  async function control(suffix: string, success: string) {
    if (!run) return
    const updated = await act(`${base}/orchestration/runs/${run.id}/${suffix}`, { method: 'POST' }, success)
    if (updated) { setRun(updated); await refresh(updated.id) }
  }

  async function decide(approval: Approval, decision: 'approve' | 'reject') {
    const result = await act(`${base}/approvals/${approval.id}/decision`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ decision, fingerprint: approval.fingerprint ?? null, acknowledge_no_external_authorization: acknowledged }) }, decision === 'approve' ? 'Workflow approval recorded. It does not authorize any external action.' : 'Approval rejected.')
    if (result) { setAcknowledged(false); await refresh(run?.id) }
  }

  async function exportEvidence() {
    if (!run) return
    const response = await api(`${base}/orchestration/runs/${run.id}/export`)
    if (!response.ok) { setMessage(await detail(response)); return }
    const blob = new Blob([JSON.stringify(await response.json(), null, 2)], { type: 'application/json' })
    const link = document.createElement('a')
    link.href = URL.createObjectURL(blob); link.download = `workflow-${run.id}.json`; link.click()
    URL.revokeObjectURL(link.href)
    setMessage('Sanitized workflow evidence exported.')
  }

  const columns = useMemo(() => levels(run?.steps ?? []), [run?.steps])
  const pending = (run?.approvals ?? []).filter(item => item.state === 'pending')
  const toggleLocale = (locale: string) => setForm(current => ({ ...current, listing_languages: current.listing_languages.includes(locale) ? current.listing_languages.filter(item => item !== locale) : [...current.listing_languages, locale] }))

  return (
    <section className="console-workspace orchestration-workspace">
      <div className="section-heading"><div><h3>Release orchestration</h3><p>Coordinates analysis, build, listing, assets, compliance, QA and publishing preparation. Never publishes automatically.</p></div><button className="filter-button" onClick={() => void refresh()} disabled={busy}><RefreshCw size={13} /> Refresh</button></div>
      {message && <div className="notice"><AlertCircle size={14} /> {message}</div>}

      <div className="console-grid">
        <div className="console-card">
          <h4>Prepare Release</h4>
          <fieldset className="mode-picker" aria-label="Execution mode">
            {Object.entries(MODES).map(([mode, text]) => (
              <label key={mode} className={form.execution_mode === mode ? 'mode-option selected' : 'mode-option'}>
                <input type="radio" name="execution-mode" value={mode} checked={form.execution_mode === mode} onChange={() => setForm({ ...form, execution_mode: mode })} />
                <span><strong>{label(mode)}</strong><small>{text}</small></span>
              </label>
            ))}
          </fieldset>
          <div className="form-pair">
            <label>Branch<input value={form.branch} placeholder="default branch" onChange={event => setForm({ ...form, branch: event.target.value })} /></label>
            <label>Commit SHA<input value={form.commit_sha} placeholder="latest on branch" onChange={event => setForm({ ...form, commit_sha: event.target.value.trim().toLowerCase() })} /></label>
            <label>Module<input value={form.module_path} onChange={event => setForm({ ...form, module_path: event.target.value })} /></label>
            <label>Variant<input value={form.variant} onChange={event => setForm({ ...form, variant: event.target.value })} /></label>
            <label>Signing profile<select value={form.signing_profile_id} onChange={event => setForm({ ...form, signing_profile_id: event.target.value })}><option value="">Select later (build will pause)</option>{profiles.filter(item => !item.test_only).map(item => <option key={item.id} value={item.id}>{item.name}{item.production_approved ? '' : ' (needs production approval)'}</option>)}</select></label>
            <label>Creative template<select value={form.creative_template} onChange={event => setForm({ ...form, creative_template: event.target.value })}>{TEMPLATES.map(item => <option key={item}>{item}</option>)}</select></label>
            <label>Compliance profile<select value={form.compliance_profile} onChange={event => setForm({ ...form, compliance_profile: event.target.value })}><option value="evidence_bound_default">Evidence-bound default</option><option value="families_review">Families review emphasis</option></select></label>
            <label>Target testing track<select value={form.target_track} disabled><option value="internal">internal</option></select></label>
          </div>
          <div className="locale-picker" role="group" aria-label="Listing languages">{LOCALES.map(locale => <label key={locale} className="checkbox-label"><input type="checkbox" checked={form.listing_languages.includes(locale)} onChange={() => toggleLocale(locale)} /> {locale}</label>)}</div>
          <button className="primary-button" disabled={busy || !form.listing_languages.length} onClick={() => void prepareRelease()}><Play size={13} /> Prepare Release</button>
          <small>Pauses for missing credentials, evidence, signing approval or compliance confirmations. Each external action keeps its own approval.</small>
        </div>

        <div className="console-card">
          <h4>Resources</h4>
          {resources ? <dl className="resource-list">
            <div><dt>AI budget</dt><dd>{resources.ai.mode} · ${resources.ai.remaining_usd.toFixed(2)} of ${resources.ai.monthly_budget_usd.toFixed(2)} left</dd></div>
            <div><dt>Workflow AI cost</dt><dd>est. ${resources.ai.workflow_estimated_usd.toFixed(4)} · reported ${resources.ai.workflow_reported_usd.toFixed(4)}</dd></div>
            <div><dt>Builds</dt><dd>{resources.builds.running} running · {resources.builds.queued} queued · {resources.builds.orchestration_slots} slot(s)</dd></div>
            <div><dt>Browser sessions</dt><dd>{resources.browser_sessions.active}/{resources.browser_sessions.limit} · live {resources.browser_sessions.live_enabled ? 'enabled' : 'disabled'}</dd></div>
            <div><dt>Devices</dt><dd>{resources.devices.adb_available ? 'ADB available' : 'ADB unavailable'}</dd></div>
            <div><dt>Package locks</dt><dd>{resources.package_locks.length ? resources.package_locks.map(item => `${item.package_name} (${item.owner_kind}, ${item.state})`).join(', ') : 'none'}</dd></div>
            <div><dt>Disk free</dt><dd>{resources.disk.orchestration.free_mb ?? '?'} MB (min {resources.disk.minimum_free_mb} MB)</dd></div>
            <div><dt>Workflows</dt><dd>{resources.workflows.active}/{resources.workflows.limit} active</dd></div>
          </dl> : <small>Loading resource status…</small>}
        </div>
      </div>

      <div className="console-card">
        <h4>Execution history</h4>
        {runs.length ? <div className="run-history">{runs.map(item => <button key={item.id} className={run?.id === item.id ? 'primary-button' : 'filter-button'} onClick={() => void loadRun(item.id)}>{item.template_name} · {label(item.state)} · {item.simulated ? 'SIMULATED' : item.execution_mode}</button>)}</div> : <small>No workflow runs yet.</small>}
      </div>

      {run && <div className="console-card" aria-label="Workflow run">
        <div className="run-header">
          <div>
            <h4>{run.template_name}</h4>
            <p><GitBranch size={12} /> {run.commit_sha ? <code>{run.commit_sha.slice(0, 12)}</code> : 'commit not yet resolved'} · {run.progress}</p>
          </div>
          <span className={run.simulated ? 'mode-badge simulated' : 'mode-badge actual'}>{run.simulated ? 'SIMULATED — not real operations' : `ACTUAL — ${label(run.execution_mode)}`}</span>
          <span className={`state-pill state-${run.state}`}>{label(run.state)}</span>
        </div>
        <small>{run.mode_description}</small>
        {run.readiness && <div className={run.readiness.complete ? 'readiness ready' : 'readiness'}>
          {run.readiness.complete ? <CheckCircle2 size={14} /> : <ShieldCheck size={14} />}
          <span><strong>Release readiness: </strong>{run.readiness.complete ? (run.simulated ? 'simulation complete — never publishable' : 'ready for release review') : `${run.readiness.pending_approvals} approval(s) pending, ${run.readiness.missing_inputs.length} step(s) waiting`}. {run.readiness.live_eligibility_note}. Automatic publishing: off.</span>
        </div>}
        <div className="console-actions">
          <button className="filter-button" disabled={busy || !ACTIVE.has(run.state)} onClick={() => void control('cancel', 'Cancellation requested and propagated to running jobs.')}><Square size={12} /> Cancel run</button>
          <button className="filter-button" disabled={busy} onClick={() => void control('refresh-source', 'Source re-resolved; changed commits invalidate dependent outputs.')}><GitBranch size={12} /> Refresh source</button>
          <button className="filter-button" onClick={() => void exportEvidence()}><Download size={12} /> Export evidence</button>
        </div>

        <h4>Dependency graph</h4>
        <div className="dag" role="list" aria-label="Dependency graph">
          {columns.map((column, index) => <div className="dag-column" key={index}>{column.map(step => (
            <div role="listitem" key={step.key} className={`dag-node state-${step.state}`} title={step.depends_on.length ? `Depends on: ${step.depends_on.join(', ')}` : 'No dependencies'}>
              <strong>{step.name}</strong><small>{step.agent_name}</small><span>{label(step.state)}{step.optional ? ' · optional' : ''}</span>
            </div>))}</div>)}
        </div>

        <h4>Agents and steps</h4>
        <div className="step-table">{(run.steps ?? []).map(step => (
          <div className="console-audit" key={step.key}>
            <strong>{step.name} — <span className={`state-text state-${step.state}`}>{label(step.state)}</span> <small>attempt {step.attempt_count}/{step.max_attempts}</small></strong>
            {step.waiting_reason && <span>{step.waiting_reason}</span>}
            {step.missing_inputs.length > 0 && <ul className="missing-list">{step.missing_inputs.slice(0, 6).map(item => <li key={item}>{item}</li>)}</ul>}
            {step.error_code && <span>Error: {step.error_code}{step.error_message ? ` — ${step.error_message}` : ''}</span>}
            {step.invalidation_reason && <small>Invalidated: {step.invalidation_reason}</small>}
            {step.outputs.filter(ref => ref.valid).map(ref => <small key={ref.id}>{ref.simulated ? 'SIMULATED ' : ''}{ref.kind}: <code>{ref.ref_id.slice(0, 12)}</code>{ref.sha256 ? ` · sha256 ${ref.sha256.slice(0, 12)}` : ''}</small>)}
            {step.retryable && <button className="filter-button" disabled={busy} onClick={() => void control(`steps/${step.key}/retry`, `${step.name} retry queued.`)}>Retry {step.name}</button>}
          </div>))}</div>

        <h4>Outstanding approvals</h4>
        {pending.length ? <>
          <label className="checkbox-label"><input type="checkbox" checked={acknowledged} onChange={event => setAcknowledged(event.target.checked)} /> I understand a workflow approval never authorizes a Google Play or Console action.</label>
          {pending.map(item => <div className="console-audit" key={item.id}><strong>{label(item.kind)}</strong><span>{item.summary}</span>
            {item.resolvable_here ? <div className="console-actions"><button className="primary-button" disabled={busy || !acknowledged} onClick={() => void decide(item, 'approve')}>Approve {label(item.kind)}</button><button className="filter-button" disabled={busy || !acknowledged} onClick={() => void decide(item, 'reject')}>Reject</button></div>
              : <small>Approve in its own workspace: <code>{item.resolution_path ?? 'owning workspace'}</code></small>}
          </div>)}
        </> : <small>No outstanding approvals for this run.</small>}

        {(run.costs ?? []).length > 0 && <><h4>Cost</h4>{run.costs!.map(item => <div className="console-audit" key={item.operation}><strong>{item.operation}</strong><span>{item.model} · est. ${item.estimated_usd.toFixed(4)}{item.reported_usd != null ? ` · reported $${item.reported_usd.toFixed(4)}` : ''} · {item.state}</span></div>)}</>}

        <h4>Logs</h4>
        <div className="event-log">{(run.events ?? []).slice(0, 40).map(item => <div key={item.id}><small>{new Date(item.created_at).toLocaleTimeString()}</small> {item.message}</div>)}</div>
      </div>}

      <div className="console-card" aria-label="Approval center">
        <h4>Approval center</h4>
        <small>{center?.policy}</small>
        {(center?.pending ?? []).length === 0 && (center?.independent ?? []).length === 0 && <small>Nothing is waiting for approval.</small>}
        {(center?.independent ?? []).map(item => <div className="console-audit" key={`${item.kind}-${item.subject_id}`}><strong>{label(item.kind)}</strong><span>{item.summary}</span><small>Own boundary: <code>{item.resolution_path}</code></small></div>)}
        {(center?.pending ?? []).filter(item => item.run_id !== run?.id).map(item => <div className="console-audit" key={item.id}><strong>{label(item.kind)}</strong><span>{item.summary}</span></div>)}
      </div>
    </section>
  )
}
