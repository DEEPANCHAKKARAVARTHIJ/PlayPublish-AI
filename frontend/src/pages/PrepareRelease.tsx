import { useEffect, useMemo, useState } from 'react'
import { ChevronLeft, ChevronRight, Rocket } from 'lucide-react'
import { getJson, sendJson } from '../app/api'
import type { PageContext } from '../app/App'
import { href, navigate } from '../app/router'
import { BoundaryNote, Card, EmptyState, KeyValues, ModeBadge, Notice, PageHeader, Sha, StatusBadge } from '../app/ui'

const STEPS = ['Application and commit', 'Build and signing', 'Listings and AI', 'Creative and capture', 'Compliance', 'Testing track', 'Review', 'Start'] as const
const LOCALES = ['en-US', 'en-GB', 'hi-IN', 'ta-IN', 'es-ES', 'fr-FR']

type Profile = { id: string; name: string; test_only: boolean; production_approved: boolean }
type Build = { id: string; status: string; commit_sha: string; variant: string; artifacts: { id: string; type: string; sha256: string; validation: Record<string, unknown> }[] }
type Agent = { key: string; name: string; capability: { available: boolean; detail: string; missing: string[] } }
type Compliance = { id: string; readiness: string; readiness_details?: { missing?: string[]; contradictions?: string[] }; confirmations?: Record<string, { value: unknown }> }
type Resources = { ai: { mode: string; per_generation_limit_usd: number; remaining_usd: number } }

export type WizardState = {
  applicationId: string; executionMode: string; branch: string; commitSha: string; fixtureRevision: number
  modulePath: string; variant: string; signingProfileId: string
  languages: string[]; creativeTemplate: string; capture: 'skip' | 'required'; apkId: string; device: string; scenarioId: string; confirmPhysical: boolean
  complianceProfile: string; track: string
}

export function buildRequest(state: WizardState) {
  const body: Record<string, unknown> = {
    execution_mode: state.executionMode, module_path: state.modulePath, variant: state.variant,
    listing_languages: state.languages, creative_template: state.creativeTemplate, compliance_profile: state.complianceProfile,
    target_track: state.track, gameplay_capture: state.capture,
  }
  if (state.executionMode === 'simulated') body.fixture_revision = state.fixtureRevision
  if (state.branch) body.branch = state.branch
  if (state.commitSha) body.commit_sha = state.commitSha
  if (state.signingProfileId) body.signing_profile_id = state.signingProfileId
  if (state.capture === 'required') {
    body.capture_apk_artifact_id = state.apkId || undefined
    body.capture_device_serial = state.device || undefined
    body.capture_scenario_id = state.scenarioId || undefined
    body.confirm_physical_device = state.confirmPhysical
  }
  return body
}

/** Prerequisites the developer can see before anything starts. */
export function missingPrerequisites(state: WizardState, agents: Agent[], profiles: Profile[]): string[] {
  const missing: string[] = []
  if (!state.applicationId) missing.push('Select an application')
  if (!state.languages.length) missing.push('Select at least one listing language')
  if (state.executionMode !== 'simulated') {
    const profile = profiles.find(item => item.id === state.signingProfileId)
    if (!profile) missing.push('Select a signing profile (the build pauses until one is approved)')
    else if (!profile.production_approved) missing.push(`Signing profile "${profile.name}" still needs production approval`)
  }
  if (state.capture === 'required') {
    if (!state.apkId) missing.push('Select a verified APK built from the release commit')
    if (!state.device) missing.push('Select an online emulator or device')
    if (!state.scenarioId) missing.push('Select a screenshot scenario')
  }
  agents.filter(item => !item.capability.available).forEach(item => {
    missing.push(`${item.name}: ${item.capability.detail}${item.capability.missing.length ? ` (${item.capability.missing.join(', ')})` : ''}`)
  })
  return missing
}

export default function PrepareRelease({ api, apps, appId }: PageContext) {
  const [step, setStep] = useState(0)
  const initialApp = apps.find(item => item.id === appId) ?? null
  const [state, setState] = useState<WizardState>({
    applicationId: initialApp?.id ?? '', executionMode: initialApp?.simulated ? 'simulated' : 'local', branch: '', commitSha: '', fixtureRevision: 1,
    modulePath: ':app', variant: 'release', signingProfileId: '', languages: ['en-US'], creativeTemplate: 'clean-gameplay-showcase',
    capture: 'skip', apkId: '', device: '', scenarioId: '', confirmPhysical: false, complianceProfile: 'evidence_bound_default', track: 'internal',
  })
  const app = apps.find(item => item.id === state.applicationId) ?? null
  const [commits, setCommits] = useState<{ commit_sha: string; message: string }[]>([])
  const [profiles, setProfiles] = useState<Profile[]>([])
  const [builds, setBuilds] = useState<Build[]>([])
  const [templates, setTemplates] = useState<{ id: string; name: string }[]>([])
  const [devices, setDevices] = useState<{ serial: string; profile: string }[]>([])
  const [scenarios, setScenarios] = useState<{ id: string; name: string }[]>([])
  const [compliance, setCompliance] = useState<Compliance | null>(null)
  const [agents, setAgents] = useState<Agent[]>([])
  const [resources, setResources] = useState<Resources | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const update = (patch: Partial<WizardState>) => setState(current => ({ ...current, ...patch }))

  useEffect(() => {
    if (app) update({ executionMode: app.simulated ? 'simulated' : (state.executionMode === 'simulated' ? 'local' : state.executionMode) })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [app?.id])

  useEffect(() => {
    if (!state.applicationId) return
    const id = state.applicationId
    const load = async <T,>(path: string, fallback: T): Promise<T> => { try { return await getJson<T>(api, path) } catch { return fallback } }
    void (async () => {
      setProfiles(await load<Profile[]>(`/applications/${id}/signing-profiles`, []))
      setBuilds(await load<Build[]>(`/applications/${id}/builds`, []))
      const templateData = await load<{ templates: { id: string; name: string }[]; device_readiness?: { devices?: { serial: string; profile: string }[] } }>(`/applications/${id}/assets/templates`, { templates: [] })
      setTemplates(templateData.templates); setDevices(templateData.device_readiness?.devices ?? [])
      setScenarios(await load<{ id: string; name: string }[]>(`/applications/${id}/screenshot-scenarios`, []))
      const reports = await load<Compliance[]>(`/applications/${id}/compliance`, [])
      setCompliance(reports[0] ? await load<Compliance | null>(`/applications/${id}/compliance/${reports[0].id}`, reports[0]) : null)
      if (!app?.simulated) {
        const repository = await load<{ default_branch: string } | null>(`/applications/${id}/repository`, null)
        if (repository) setCommits(await load<{ commit_sha: string; message: string }[]>(`/applications/${id}/repository/commits?branch=${encodeURIComponent(repository.default_branch)}`, []))
      }
      setResources(await load<Resources | null>('/orchestration/resources', null))
    })()
  }, [api, state.applicationId, app?.simulated])

  useEffect(() => {
    void getJson<Agent[]>(api, `/orchestration/agents?mode=${state.executionMode}`).then(setAgents).catch(() => setAgents([]))
  }, [api, state.executionMode])

  const apks = useMemo(() => builds.flatMap(build => build.artifacts.filter(item => item.type === 'apk').map(item => ({ ...item, build }))), [builds])
  const missing = missingPrerequisites(state, agents, profiles)
  const paid = resources?.ai.mode === 'openai'
  const estimate = paid ? (resources?.ai.per_generation_limit_usd ?? 0) * state.languages.length : 0

  async function start() {
    setBusy(true); setError('')
    try {
      const run = await sendJson<{ id: string }>(api, `/applications/${state.applicationId}/orchestration/prepare-release`, 'POST', buildRequest(state), { 'Idempotency-Key': `wizard-${crypto.randomUUID()}` })
      navigate(href('workflows', run.id, { app: state.applicationId }))
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'The workflow could not start')
    } finally { setBusy(false) }
  }

  if (!apps.length) return <><PageHeader title="Prepare Release" /><EmptyState title="Add an application first" action={<a className="btn btn-primary" href="#/applications">Applications</a>} /></>

  return (
    <>
      <PageHeader title="Prepare Release" description="Guided, persistent release preparation. Safe local steps run automatically; nothing is published." />
      <ol className="wizard-steps" aria-label="Wizard progress">
        {STEPS.map((label, index) => (
          <li key={label} className={index === step ? 'current' : index < step ? 'done' : ''} aria-current={index === step ? 'step' : undefined}>
            <button type="button" className="link-button" onClick={() => setStep(index)}><span>{index + 1}</span> {label}</button>
          </li>
        ))}
      </ol>
      <Card title={`Step ${step + 1}: ${STEPS[step]}`} label="Wizard step">
        {step === 0 && (
          <div className="form-grid">
            <label>Application<select value={state.applicationId} onChange={event => update({ applicationId: event.target.value })}><option value="">Select</option>{apps.map(item => <option key={item.id} value={item.id}>{item.name}{item.simulated ? ' (simulated)' : ''}</option>)}</select></label>
            <fieldset className="radio-group"><legend>Execution mode</legend>
              {(app?.simulated ? ['simulated'] : ['local', 'live_preparation']).map(mode => (
                <label key={mode} className="radio"><input type="radio" name="mode" checked={state.executionMode === mode} onChange={() => update({ executionMode: mode })} /> <ModeBadge simulated={mode === 'simulated'} mode={mode} />
                  <small>{mode === 'simulated' ? 'Deterministic fixture evidence; never publishable.' : mode === 'local' ? 'Real local operations and publishing dry-run checks.' : 'Prepares, never executes, an internal-testing release.'}</small></label>
              ))}
            </fieldset>
            {app?.simulated ? (
              <label>Fixture revision<input type="number" min={1} max={1000} value={state.fixtureRevision} onChange={event => update({ fixtureRevision: Number(event.target.value) || 1 })} /></label>
            ) : (
              <>
                <label>Branch<input placeholder="default branch" value={state.branch} onChange={event => update({ branch: event.target.value })} /></label>
                <label>Source commit<select value={state.commitSha} onChange={event => update({ commitSha: event.target.value })}><option value="">Latest on branch</option>{commits.map(item => <option key={item.commit_sha} value={item.commit_sha}>{item.commit_sha.slice(0, 12)} · {item.message}</option>)}</select></label>
                {!commits.length && <Notice tone="warning">No commits loaded. Validate the repository in Applications first.</Notice>}
              </>
            )}
          </div>
        )}
        {step === 1 && (
          <div className="form-grid">
            <label>Module<input value={state.modulePath} onChange={event => update({ modulePath: event.target.value })} /></label>
            <label>Build variant<input value={state.variant} onChange={event => update({ variant: event.target.value })} /></label>
            <label>Signing profile<select value={state.signingProfileId} onChange={event => update({ signingProfileId: event.target.value })}><option value="">{state.executionMode === 'simulated' ? 'Not used in simulation' : 'Select a profile'}</option>{profiles.filter(item => !item.test_only).map(item => <option key={item.id} value={item.id}>{item.name}{item.production_approved ? ' (production approved)' : ' (needs production approval)'}</option>)}</select></label>
            <p className="muted">Builds use the trusted worker image. Test-only keys are never eligible for publishing.</p>
          </div>
        )}
        {step === 2 && (
          <div className="form-grid">
            <fieldset className="checkbox-group"><legend>Listing languages</legend>
              {LOCALES.map(locale => <label key={locale} className="checkbox"><input type="checkbox" checked={state.languages.includes(locale)} onChange={() => update({ languages: state.languages.includes(locale) ? state.languages.filter(item => item !== locale) : [...state.languages, locale] })} /> {locale}</label>)}
            </fieldset>
            <KeyValues items={[
              ['AI generation mode', resources ? resources.ai.mode : 'loading'],
              ['Estimated maximum cost', paid ? `$${estimate.toFixed(4)} (per-generation ceiling × ${state.languages.length})` : '$0 (mock mode)'],
              ['Monthly budget remaining', resources ? `$${resources.ai.remaining_usd.toFixed(2)}` : '—'],
            ]} />
            <p className="muted">{paid ? 'Each paid generation needs its own cost authorization bound to this commit, model, inputs and ceiling.' : 'Mock generation supports English locales only; other locales will wait for input.'} The AI mode is set in backend configuration.</p>
          </div>
        )}
        {step === 3 && (
          <div className="form-grid">
            <label>Creative template<select value={state.creativeTemplate} onChange={event => update({ creativeTemplate: event.target.value })}>{(templates.length ? templates : [{ id: 'clean-gameplay-showcase', name: 'Clean Gameplay Showcase' }]).map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
            <fieldset className="radio-group"><legend>Gameplay screenshots</legend>
              <label className="radio"><input type="radio" checked={state.capture === 'skip'} onChange={() => update({ capture: 'skip' })} /> Skip — no gameplay screenshots are claimed</label>
              <label className="radio"><input type="radio" disabled={state.executionMode === 'simulated'} checked={state.capture === 'required'} onChange={() => update({ capture: 'required' })} /> Capture from a real APK and device{state.executionMode === 'simulated' ? ' (not available in simulation)' : ''}</label>
            </fieldset>
            {state.capture === 'required' && (
              <>
                <label>Verified APK<select value={state.apkId} onChange={event => update({ apkId: event.target.value })}><option value="">Select</option>{apks.map(item => <option key={item.id} value={item.id}>{item.build.variant} · {item.build.commit_sha.slice(0, 12)} · {item.sha256.slice(0, 10)}</option>)}</select></label>
                <label>Emulator or device<select value={state.device} onChange={event => update({ device: event.target.value })}><option value="">Select</option>{devices.map(item => <option key={item.serial} value={item.serial}>{item.serial} ({item.profile})</option>)}</select></label>
                <label>Screenshot scenario<select value={state.scenarioId} onChange={event => update({ scenarioId: event.target.value })}><option value="">Select</option>{scenarios.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
                {devices.some(item => item.serial === state.device && item.profile === 'physical') && <label className="checkbox"><input type="checkbox" checked={state.confirmPhysical} onChange={event => update({ confirmPhysical: event.target.checked })} /> I confirm capture on this physical device</label>}
                {(!apks.length || !devices.length || !scenarios.length) && <Notice tone="warning">Missing: {[!apks.length && 'an APK build', !devices.length && 'an online device', !scenarios.length && 'a scenario'].filter(Boolean).join(', ')}. The workflow will pause at capture until they exist.</Notice>}
              </>
            )}
          </div>
        )}
        {step === 4 && (
          <div className="form-grid">
            <label>Compliance profile<select value={state.complianceProfile} onChange={event => update({ complianceProfile: event.target.value })}><option value="evidence_bound_default">Evidence-bound default</option><option value="families_review">Families review emphasis</option></select></label>
            {compliance ? (
              <>
                <KeyValues items={[['Latest report', <Sha value={compliance.id} />], ['Readiness', <StatusBadge state={compliance.readiness} />]]} />
                {(compliance.readiness_details?.missing ?? []).length > 0 && <><h3>Missing confirmations</h3><ul className="missing">{compliance.readiness_details!.missing!.map(item => <li key={item}>{item}</li>)}</ul></>}
                {compliance.confirmations && <><h3>Confirmed facts</h3><KeyValues items={Object.entries(compliance.confirmations).slice(0, 10).map(([key, value]) => [key.replace(/_/g, ' '), String((value as { value: unknown })?.value ?? '')])} /></>}
              </>
            ) : <p className="muted">No compliance report yet; the workflow prepares one and waits for your confirmations.</p>}
            <p className="muted">Compliance preparation is not a legal determination or Google Play certification.</p>
          </div>
        )}
        {step === 5 && (
          <div className="form-grid">
            <label>Target testing track<select value={state.track} onChange={event => update({ track: event.target.value })}><option value="internal">Internal testing</option></select></label>
            <p className="muted">Production and other tracks are not available. Live preparation only prepares internal-testing operations; each one needs its own approval in Publishing.</p>
          </div>
        )}
        {step === 6 && (
          <>
            <KeyValues items={[
              ['Application', app ? <>{app.name} <ModeBadge simulated={app.simulated} /></> : '—'],
              ['Mode', state.executionMode], ['Commit', state.commitSha ? <Sha value={state.commitSha} /> : (app?.simulated ? `fixture revision ${state.fixtureRevision}` : 'latest on branch')],
              ['Build', `${state.modulePath} ${state.variant}`], ['Signing profile', profiles.find(item => item.id === state.signingProfileId)?.name ?? 'none'],
              ['Languages', state.languages.join(', ')], ['Creative template', state.creativeTemplate],
              ['Gameplay capture', state.capture === 'required' ? 'required' : 'skipped'], ['Track', state.track],
              ['Estimated AI cost', paid ? `$${estimate.toFixed(4)}` : '$0'],
            ]} />
            <h3>Prerequisites</h3>
            {missing.length ? <ul className="missing">{missing.map(item => <li key={item}>{item}</li>)}</ul> : <p>No missing prerequisites detected.</p>}
            {missing.length > 0 && <Notice tone="warning">You can still start: the workflow runs everything it safely can and pauses at each missing prerequisite.</Notice>}
          </>
        )}
        {step === 7 && (
          <>
            <BoundaryNote>Starting runs safe local preparation only. It never publishes, never sends anything for review, and every Google Play or Play Console action keeps its own approval.</BoundaryNote>
            {error && <p className="field-error" role="alert">{error}</p>}
            <button type="button" className="btn btn-primary" disabled={busy || !state.applicationId || !state.languages.length} onClick={() => void start()}><Rocket size={14} aria-hidden /> {busy ? 'Starting…' : 'Start release preparation'}</button>
          </>
        )}
        <div className="wizard-nav">
          <button type="button" className="btn" disabled={step === 0} onClick={() => setStep(step - 1)}><ChevronLeft size={14} aria-hidden /> Back</button>
          {step < STEPS.length - 1 && <button type="button" className="btn btn-primary" disabled={step === 0 && !state.applicationId} onClick={() => setStep(step + 1)}>Next <ChevronRight size={14} aria-hidden /></button>}
        </div>
      </Card>
    </>
  )
}
