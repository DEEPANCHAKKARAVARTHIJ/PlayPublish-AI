import { useEffect, useState } from 'react'
import { Activity, AlertCircle, CheckCircle2, ShieldCheck } from 'lucide-react'

type Props = { applicationId: string; packageName: string | null; api: (path: string, init?: RequestInit) => Promise<Response> }
type Profile = { id: string; name: string; selected_account_label: string; account_verified: boolean; state: string }
type Session = { id: string; mode: string; state: string; package_name: string; account_verified: boolean; last_error_code?: string | null }
type Job = { id: string; workflow_type: string; mode: string; state: string; progress: string; error_code?: string | null; plan_fingerprint: string; manifest_id?: string | null; manifest_fingerprint?: string | null; workflow_metadata?: Record<string, unknown>; action_plan?: Record<string, unknown>[]; preview?: { metadata: Record<string, unknown>; actions: Record<string, unknown>[] }; attempts?: { action_index: number; action_type: string; state: string; summary: string; evidence_id?: string | null }[]; interventions?: { type: string; message: string; state: string }[] }
type Audit = { id: string; action: string; state: string; actor: string; created_at: string; details: Record<string, unknown> }

export default function PlayConsoleWorkspace({ applicationId, packageName, api }: Props) {
  const [readiness, setReadiness] = useState<Record<string, unknown> | null>(null)
  const [profiles, setProfiles] = useState<Profile[]>([])
  const [sessions, setSessions] = useState<Session[]>([])
  const [jobs, setJobs] = useState<Job[]>([])
  // Live plans are bound to the developer account the developer names here (from the
  // Play Console URL .../developers/<id>/...); every mutation is checked against it.
  const [developerId, setDeveloperId] = useState('')
  const [audit, setAudit] = useState<Audit[]>([])
  const [evidenceImage, setEvidenceImage] = useState('')
  const [profileId, setProfileId] = useState('')
  const [sessionId, setSessionId] = useState('')
  const [appPackage, setAppPackage] = useState(packageName ?? '')
  const [profileName, setProfileName] = useState('Default')
  const [accountLabel, setAccountLabel] = useState('Selected Play Console account')
  const [accountEmail, setAccountEmail] = useState('')
  const [reconciliationStatus, setReconciliationStatus] = useState('unresolved')
  const [reconciliationNote, setReconciliationNote] = useState('')
  const [confirmLockRelease, setConfirmLockRelease] = useState(false)
  const [mode, setMode] = useState('mock')
  const [appName, setAppName] = useState('')
  const [job, setJob] = useState<Job | null>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)

  async function refresh() {
    const [ready, profileResponse, sessionResponse, jobResponse, auditResponse] = await Promise.all([
      api(`/applications/${applicationId}/play-console/readiness`),
      api(`/applications/${applicationId}/play-console/profiles`),
      api(`/applications/${applicationId}/play-console/sessions`),
      api(`/applications/${applicationId}/play-console/jobs`),
      api(`/applications/${applicationId}/play-console/audit`),
    ])
    if (ready.ok) setReadiness(await ready.json())
    if (profileResponse.ok) {
      const rows: Profile[] = await profileResponse.json(); setProfiles(rows)
      if (!profileId && rows.length) setProfileId(rows[0].id)
    }
    if (sessionResponse.ok) {
      const rows: Session[] = await sessionResponse.json(); setSessions(rows)
      if (!sessionId && rows.length) setSessionId(rows[0].id)
    }
    if (jobResponse.ok) setJobs(await jobResponse.json())
    if (auditResponse.ok) setAudit(await auditResponse.json())
  }
  useEffect(() => { void refresh() }, [applicationId])
  useEffect(() => {
    if (!job || !['queued', 'running'].includes(job.state)) return
    const timer = window.setInterval(async () => {
      const response = await api(`/applications/${applicationId}/play-console/jobs/${job.id}`)
      if (response.ok) setJob(await response.json())
    }, 1600)
    return () => window.clearInterval(timer)
  }, [applicationId, job?.id, job?.state])

  async function createProfile() {
    setBusy(true); setMessage('')
    try {
      const response = await api(`/applications/${applicationId}/play-console/profiles`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: profileName, selected_account_label: accountLabel }) })
      if (!response.ok) throw new Error((await response.json()).detail ?? 'Could not create browser profile')
      const row: Profile = await response.json(); setProfiles(items => [row, ...items]); setProfileId(row.id); setMessage('Dedicated browser profile created. Account credentials remain in its local browser profile only.')
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Profile request failed') } finally { setBusy(false) }
  }
  async function createSession() {
    setBusy(true); setMessage('')
    try {
      const response = await api(`/applications/${applicationId}/play-console/sessions`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ profile_id: profileId, package_name: appPackage, mode, authorize_visible_browser: true }) })
      if (!response.ok) throw new Error((await response.json()).detail ?? 'Could not prepare session')
      const row: Session = await response.json(); setSessions(items => [row, ...items]); setSessionId(row.id); setMessage(row.mode === 'live' ? 'Visible browser session queued. Sign in manually; do not share passwords or MFA codes.' : 'Local session prepared. No browser or Google request was made.')
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Session request failed') } finally { setBusy(false) }
  }
  async function prepareRegistration() {
    if (!sessionId) { setMessage('Select or prepare a browser session first.'); return }
    setBusy(true); setMessage('')
    const metadata = { name: appName, default_language: 'en-US', application_type: 'game', pricing: 'free' }
    const actions = [
      { action: 'fill_text', label: 'App name', value: appName, evidence_path: 'metadata.name' },
      { action: 'select_option', label: 'App or game', option: 'game' },
      { action: 'select_option', label: 'Free or paid', option: 'free' },
      { action: 'request_developer_confirmation', message: 'Review account requirements, declarations and commercial choices before any application creation.' },
    ]
    try {
      const response = await api(`/applications/${applicationId}/play-console/jobs/preview`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ session_id: sessionId, workflow_type: 'application_registration', mode, metadata, actions, ...(developerId.trim() ? { console_developer_id: developerId.trim() } : {}) }) })
      if (!response.ok) throw new Error((await response.json()).detail ?? 'Could not prepare application registration preview')
      const row: Job = await response.json(); setJob({ ...row, workflow_metadata: row.preview?.metadata, action_plan: row.preview?.actions }); setMessage('Review the exact plan below. No declaration or application creation is submitted automatically.')
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Preview request failed') } finally { setBusy(false) }
  }
  async function approvePlan() {
    if (!job) return
    setBusy(true)
    try {
      const response = await api(`/applications/${applicationId}/play-console/jobs/${job.id}/approve`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ fingerprint: job.plan_fingerprint, developer_authorized: true }) })
      if (!response.ok) throw new Error((await response.json()).detail ?? 'Could not approve plan')
      const row: Job = await response.json(); setJob({ ...row, workflow_metadata: job.workflow_metadata, action_plan: job.action_plan }); setJobs(items => [row, ...items.filter(item => item.id !== row.id)]); setMessage(row.state === 'simulated' ? 'Simulated locally. No browser or Google requests were made.' : row.state === 'prepared' ? 'Plan validated locally. No browser or Google requests were made.' : 'Approval recorded; live execution remains gated by server configuration and verified account.')
      await refresh()
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Approval failed') } finally { setBusy(false) }
  }
  async function showEvidence(evidenceId: string) {
    const response = await api(`/applications/${applicationId}/play-console/evidence/${evidenceId}/screenshot`)
    if (!response.ok) { setMessage('Redacted screenshot evidence is unavailable.'); return }
    if (evidenceImage) URL.revokeObjectURL(evidenceImage)
    setEvidenceImage(URL.createObjectURL(await response.blob()))
  }
  async function checkSession() {
    if (!sessionId) return
    const response = await api(`/applications/${applicationId}/play-console/sessions/${sessionId}/health`)
    if (!response.ok) { setMessage((await response.json()).detail ?? 'Session health check failed'); return }
    const row: Session = await response.json(); setSessions(items => items.map(item => item.id === row.id ? row : item))
    setMessage(row.state === 'manual_auth_required' ? 'Sign in or complete MFA manually in the visible browser, then check session health again.' : `Session state: ${row.state}${row.last_error_code ? ` · ${row.last_error_code}` : ''}`)
  }
  async function verifyAccount() {
    if (!profileId || !accountEmail) return
    const response = await api(`/applications/${applicationId}/play-console/profiles/${profileId}/verify-account`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ account_email: accountEmail, confirm_selected_account: true }) })
    if (!response.ok) { setMessage((await response.json()).detail ?? 'Account verification failed'); return }
    setAccountEmail(''); setMessage('Selected account identity confirmed. The email is not persisted; only a one-way identity hash is stored.'); await refresh()
  }
  async function closeSession() {
    if (!sessionId) return
    const response = await api(`/applications/${applicationId}/play-console/sessions/${sessionId}/close`, { method: 'POST' })
    if (!response.ok) { setMessage((await response.json()).detail ?? 'Session close failed'); return }
    setMessage('Browser session close requested.'); await refresh()
  }
  async function openJob(jobId: string) {
    const response = await api(`/applications/${applicationId}/play-console/jobs/${jobId}`)
    if (response.ok) setJob(await response.json())
  }
  async function cancelJob() {
    if (!job) return
    const response = await api(`/applications/${applicationId}/play-console/jobs/${job.id}/cancel`, { method: 'POST' })
    if (!response.ok) { setMessage((await response.json()).detail ?? 'Could not cancel browser job'); return }
    setJob(await response.json()); await refresh()
  }
  async function reconcileJob() {
    if (!job?.manifest_id || !job.manifest_fingerprint) return
    const evidenceIds = (job.attempts ?? []).flatMap(item => item.evidence_id ? [item.evidence_id] : [])
    const response = await api(`/applications/${applicationId}/play-console/jobs/${job.id}/reconcile`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ package_name: appPackage, manifest_fingerprint: job.manifest_fingerprint, observed_status: reconciliationStatus, evidence_note: reconciliationNote, evidence_ids: evidenceIds, confirm_package_lock_release: confirmLockRelease, developer_confirmed: true }) })
    if (!response.ok) { setMessage((await response.json()).detail ?? 'Manual reconciliation failed'); return }
    const result = await response.json(); setMessage(`Manual reconciliation recorded: ${result.observed_status}; package lock ${result.lock_released ? 'released' : 'remains blocked'}.`); await openJob(job.id); await refresh()
  }
  useEffect(() => () => { if (evidenceImage) URL.revokeObjectURL(evidenceImage) }, [evidenceImage])

  return <section className="apps-section console-workspace">
    <div className="section-heading"><div><h3>Play Console assistance</h3><p>Visible browser support with explicit approvals. Legal declarations and final app creation remain manual.</p></div><button className="filter-button" onClick={() => void refresh()}>Refresh</button></div>
    {message && <div className="notice"><AlertCircle size={16}/>{message}</div>}
    <div className="notice"><ShieldCheck size={16}/><span>Browser readiness: {String(readiness?.visible_browser_available ? 'available' : 'not installed or unavailable')} · Live mode {readiness?.live_enabled ? 'enabled by server' : 'disabled'} · no browser installation is attempted by this app.</span></div>
    <div className="console-grid">
      <div className="console-card"><h4>1. Browser profile and session</h4><label>Application package<input value={appPackage} onChange={event => setAppPackage(event.target.value)} placeholder="com.example.game"/></label><label>Profile name<input value={profileName} onChange={event => setProfileName(event.target.value)}/></label><label>Account label<input value={accountLabel} onChange={event => setAccountLabel(event.target.value)}/></label><button className="filter-button" disabled={busy} onClick={() => void createProfile()}>Create profile</button><label>Profile<select value={profileId} onChange={event => setProfileId(event.target.value)}><option value="">Select profile</option>{profiles.map(item => <option key={item.id} value={item.id}>{item.name} · {item.account_verified ? 'verified account' : 'not verified'}</option>)}</select></label><label>Execution mode<select value={mode} onChange={event => setMode(event.target.value)}><option value="mock">Mock · no external request</option><option value="dry_run">Dry run · local validation</option><option value="live">Live · guarded visible browser</option></select></label><button className="primary-button" disabled={busy || !profileId || !appPackage} onClick={() => void createSession()}>Prepare session</button><label>Session<select value={sessionId} onChange={event => setSessionId(event.target.value)}><option value="">Select session</option>{sessions.map(item => <option key={item.id} value={item.id}>{item.mode} · {item.state} · {item.package_name}</option>)}</select></label><div className="console-actions"><button className="filter-button" disabled={!sessionId} onClick={() => void checkSession()}>Check session health</button><button className="filter-button" disabled={!sessionId} onClick={() => void closeSession()}>Close session</button></div><label>Confirm selected account email<input type="email" autoComplete="off" value={accountEmail} onChange={event => setAccountEmail(event.target.value)} placeholder="Shown in the visible browser"/></label><button className="filter-button" disabled={!profileId || !accountEmail} onClick={() => void verifyAccount()}>Confirm account identity</button></div>
      <div className="console-card"><h4>2. Application registration preview</h4><p>Setup values are shown for review before actions are prepared. Play Console requirements can vary by account eligibility.</p><label>Application name<input value={appName} onChange={event => setAppName(event.target.value)} placeholder="Game title"/></label><label>Play Console developer account ID (required for live plans)<input inputMode="numeric" value={developerId} onChange={event => setDeveloperId(event.target.value.replace(/\D/g, ''))} placeholder="From play.google.com/console/developers/<id>"/></label><p>Default language: English (United States) · Type: Game · Pricing: Free</p><button className="primary-button" disabled={busy || !appName.trim() || !sessionId} onClick={() => void prepareRegistration()}>Prepare action plan</button>{job && <><div className="notice"><Activity size={16}/><span>{job.state.toUpperCase()} · {job.progress}{job.error_code ? ` · ${job.error_code}` : ''}</span></div><details><summary>Review action plan and fingerprint</summary><pre className="build-log">{JSON.stringify({ workflow: job.workflow_type, mode: job.mode, state: job.state, fingerprint: job.plan_fingerprint, metadata: job.workflow_metadata, actions: job.action_plan }, null, 2)}</pre></details>{job.state === 'prepared' && <button className="primary-button" disabled={busy} onClick={() => void approvePlan()}>Approve exact preview</button>}</>}</div>
    </div>
    {job?.attempts?.some(item => item.evidence_id) && <div className="console-card"><h4>Browser evidence</h4>{job.attempts.filter(item => item.evidence_id).map(item => <button className="row-action" key={item.evidence_id} onClick={() => item.evidence_id && void showEvidence(item.evidence_id)}>View redacted evidence · action {item.action_index + 1}</button>)}{evidenceImage && <img className="console-evidence" src={evidenceImage} alt="Redacted Play Console evidence"/>}</div>}
    {job && <div className="console-card"><h4>Job controls and reconciliation</h4><p>{job.progress}{job.error_code ? ` · ${job.error_code}` : ''}</p>{job.interventions?.filter(item => item.state === 'pending').map((item, index) => <div className="notice" key={`${item.type}-${index}`}><AlertCircle size={16}/><span>Manual intervention required: {item.message}</span></div>)}{['queued', 'running', 'awaiting_confirmation', 'awaiting_manual_intervention'].includes(job.state) && <button className="filter-button" onClick={() => void cancelJob()}>Cancel job</button>}{job.state === 'unknown' && job.workflow_type === 'store_listing' && job.manifest_fingerprint && <><p>Review Play Console manually and compare the exact approved listing manifest. An AI interpretation alone cannot release this package lock.</p><label>Observed state<select value={reconciliationStatus} onChange={event => setReconciliationStatus(event.target.value)}><option value="unresolved">Unresolved · keep lock blocked</option><option value="manifest_matches">Listing matches approved manifest</option><option value="no_change_confirmed">No change remains</option></select></label><label>Developer observation note<textarea value={reconciliationNote} onChange={event => setReconciliationNote(event.target.value)} minLength={20} maxLength={2000}/></label><label className="checkbox-label"><input type="checkbox" checked={confirmLockRelease} onChange={event => setConfirmLockRelease(event.target.checked)}/> I reviewed this exact package and confirm it is safe to release its lock</label><button className="primary-button" disabled={!reconciliationNote.trim() || (reconciliationStatus !== 'unresolved' && !confirmLockRelease)} onClick={() => void reconcileJob()}>Record manual reconciliation</button></>}</div>}
    <div className="console-card"><h4>Recent browser jobs</h4>{jobs.length ? jobs.map(item => <button className="row-action" key={item.id} onClick={() => void openJob(item.id)}>{item.workflow_type} · {item.mode} · {item.state}</button>) : <p>No browser jobs prepared.</p>}</div>
    <div className="console-card"><h4>Sanitized audit history</h4>{audit.length ? audit.map(item => <div className="console-audit" key={item.id}><strong>{item.action}</strong><span>{item.state} · {new Date(item.created_at).toLocaleString()}</span><small>{item.actor}</small></div>) : <p>No Play Console audit events.</p>}</div>
    <small className="console-note"><CheckCircle2 size={14}/> Simulated and prepared workflows are distinct from browser-executed and externally verified actions. Real Play Console browser acceptance has not been performed.</small>
  </section>
}
