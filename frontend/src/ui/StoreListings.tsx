import { useEffect, useState } from 'react'

type Fact = { value: string | null; status: 'verified' | 'user_confirmed' | 'inferred' | 'unknown'; evidence?: string | null; source?: string | null }
type Listing = { title: string; short_description: string; full_description: string; category: string; keywords: string[]; tags: string[]; release_notes: string; feature_highlights: string[]; screenshot_captions: string[]; localization_draft: Record<string, Record<string, string>> }
type Version = { id: string; version_number: number; locale: string; content: Listing; approved: boolean; source_commit_sha: string | null; content_sha256: string; findings: { severity: string; code: string; message: string; field_name?: string }[]; created_at: string }
type GenerationJob = { id: string; status: string; mode: string; model: string; input_tokens: number; output_tokens: number; cost_usd: number; cost_is_estimate: boolean; usage_reported: boolean; error: string | null; created_at: string }
type Props = { applicationId: string; api: (path: string, init?: RequestInit) => Promise<Response> }
const fields = [
  ['application_name', 'Public game name'], ['genre', 'Genre'], ['gameplay_mechanics', 'Gameplay mechanics'],
  ['controls', 'Controls'], ['game_modes', 'Game modes'], ['offline_online', 'Offline / online support'],
  ['advertisements', 'Advertisements'], ['in_app_purchases', 'In-app purchases'], ['target_audience', 'Target audience'],
  ['supported_languages', 'Supported languages'], ['accessibility', 'Accessibility'], ['unique_selling_points', 'Unique selling points'],
] as const
const featureChoices: Record<string, string[]> = {
  advertisements: ['present', 'absent', 'unknown'],
  in_app_purchases: ['available', 'not_available', 'unknown'],
  offline_online: ['offline_only', 'online_required', 'online_optional', 'unknown'],
}
const blank: Listing = { title: '', short_description: '', full_description: '', category: '', keywords: [], tags: [], release_notes: '', feature_highlights: [], screenshot_captions: [], localization_draft: {} }

export function StoreListings({ applicationId, api }: Props) {
  const [facts, setFacts] = useState<Record<string, Fact>>({})
  const [savedFacts, setSavedFacts] = useState<Record<string, Fact>>({})
  const [versions, setVersions] = useState<Version[]>([])
  const [selected, setSelected] = useState<Version | null>(null)
  const [content, setContent] = useState<Listing>(blank)
  const [localizationText, setLocalizationText] = useState('{}')
  const [localizationError, setLocalizationError] = useState('')
  const [locale, setLocale] = useState('en-US')
  const [mode, setMode] = useState('mock')
  const [model, setModel] = useState('mock')
  const [spend, setSpend] = useState(0)
  const [budget, setBudget] = useState(5)
  const [jobs, setJobs] = useState<GenerationJob[]>([])
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [acknowledgeWarnings, setAcknowledgeWarnings] = useState(false)

  async function refresh() {
    const [profileRes, listingsRes] = await Promise.all([api(`/applications/${applicationId}/store-listing/profile`), api(`/applications/${applicationId}/store-listing`)])
    if (profileRes.ok) { const profile = await profileRes.json(); setFacts(profile.facts); setSavedFacts(profile.facts) }
    if (listingsRes.ok) {
      const data = await listingsRes.json()
      const rows: Version[] = data.drafts.flatMap((draft: { versions: Version[] }) => draft.versions)
      setVersions(rows)
      setMode(data.mode); setModel(data.model); setSpend(data.spent_usd); setBudget(data.monthly_budget_usd)
      setJobs(data.jobs ?? [])
      if (rows.length) choose(rows[0])
      else { setSelected(null); setContent(blank) }
    }
  }
  function choose(version: Version) { setSelected(version); setContent({ ...version.content }); setLocalizationText(JSON.stringify(version.content.localization_draft, null, 2)); setLocalizationError(''); setAcknowledgeWarnings(false) }
  useEffect(() => { void refresh() }, [applicationId])

  async function saveFacts() {
    setBusy(true); setNotice('')
    try {
      const updates = Object.fromEntries(fields.filter(([key]) => JSON.stringify(facts[key]) !== JSON.stringify(savedFacts[key])).map(([key]) => [key, facts[key] ?? { value: null, status: 'unknown' }]))
      if (!Object.keys(updates).length) { setNotice('No game information changed.'); return }
      const res = await api(`/applications/${applicationId}/store-listing/profile`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ facts: updates }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Could not save game facts')
      const nextFacts = (await res.json()).facts; setFacts(nextFacts); setSavedFacts(nextFacts); setNotice('Game information saved. Only verified or confirmed facts are eligible for generation.')
    } catch (e) { setNotice(e instanceof Error ? e.message : 'Could not save game facts') } finally { setBusy(false) }
  }
  async function generate() {
    setBusy(true); setNotice('Generating a store listing draft…')
    try {
      const res = await api(`/applications/${applicationId}/store-listing/generate`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ locale }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Generation failed')
      const result = await res.json(); choose(result.version); setVersions(rows => [result.version, ...rows]); setJobs(rows => [result.job, ...rows]); setSpend(v => v + result.job.cost_usd)
      setNotice(`${result.job.mode === 'mock' ? 'Mock draft' : 'OpenAI draft'} created. Cost $${result.job.cost_usd.toFixed(6)}; this was not submitted to Google Play.`)
    } catch (e) { setNotice(e instanceof Error ? e.message : 'Generation failed'); await refresh() } finally { setBusy(false) }
  }
  async function saveEdit() {
    if (!selected) return
    if (localizationError) { setNotice('Fix the localization JSON before saving.'); return }
    setBusy(true)
    try {
      const res = await api(`/applications/${applicationId}/store-listing/versions/${selected.id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(content) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Could not save draft')
      const updated = await res.json(); choose(updated); setVersions(rows => rows.map(item => item.id === updated.id ? updated : item)); setNotice('Draft edits saved and validation rerun.')
    } catch (e) { setNotice(e instanceof Error ? e.message : 'Could not save draft') } finally { setBusy(false) }
  }
  async function approve() {
    if (!selected) return
    setBusy(true)
    try {
      const res = await api(`/applications/${applicationId}/store-listing/versions/${selected.id}/approve`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content_sha256: selected.content_sha256, acknowledge_warnings: acknowledgeWarnings }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Approval failed')
      const approved = await res.json(); choose(approved); setVersions(rows => rows.map(item => item.id === approved.id ? approved : item)); setNotice('Draft approved by the signed-in local user. It remains unpublished.')
    } catch (e) { setNotice(e instanceof Error ? e.message : 'Approval failed') } finally { setBusy(false) }
  }
  async function exportListing() {
    if (!selected) return
    const res = await api(`/applications/${applicationId}/store-listing/versions/${selected.id}/export`)
    if (res.ok) {
      const url = URL.createObjectURL(new Blob([JSON.stringify(await res.json(), null, 2)], { type: 'application/json' }))
      const link = document.createElement('a'); link.href = url; link.download = `store-listing-v${selected.version_number}.json`; link.click(); URL.revokeObjectURL(url)
    }
  }
  async function createNewVersion() {
    if (!selected) return
    setBusy(true)
    try {
      const res = await api(`/applications/${applicationId}/store-listing/versions/${selected.id}/new-version`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(content) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Could not create a new version')
      const version = await res.json(); choose(version); setVersions(rows => [version, ...rows]); setNotice('New editable listing version created from the selected version.')
    } catch (e) { setNotice(e instanceof Error ? e.message : 'Could not create a new version') } finally { setBusy(false) }
  }
  function edit(patch: Partial<Listing>) { setContent(value => ({ ...value, ...patch })) }
  const isDirty = !!selected && JSON.stringify(content) !== JSON.stringify(selected.content)
  const hasWarnings = !!selected?.findings.some(f => f.severity === 'warning')
  const textArea = (label: string, key: 'title' | 'short_description' | 'full_description' | 'category' | 'release_notes', limit?: number) => <label className="listing-field">{label}<textarea value={content[key]} maxLength={limit} rows={key === 'full_description' ? 10 : 3} onChange={e => edit({ [key]: e.target.value })}/><small>{content[key].length}{limit ? ` / ${limit}` : ''}</small></label>

  return <section className="apps-section listing-workspace">
    <div className="section-heading"><div><h3>Store Listings</h3><p>{mode === 'mock' ? 'Mock mode · no provider API calls or usage cost.' : `OpenAI · ${model} · configurable token rates`}</p></div><span>Month spend ${spend.toFixed(4)} / ${budget.toFixed(2)}</span></div>
    {notice && <div className="notice">{notice}</div>}
    <h3>Game information <small>Confirmed facts can be used in generated copy. Inferred and unknown facts are withheld.</small></h3>
    <div className="listing-facts">{fields.map(([key, label]) => { const fact = facts[key] ?? { value: null, status: 'unknown' as const }; const locked = fact.status === 'verified'; const choices = featureChoices[key]; return <label key={key}>{label}{choices ? <select disabled={locked} aria-label={label} value={fact.value ?? 'unknown'} onChange={e => setFacts(current => ({ ...current, [key]: { ...fact, value: e.target.value, status: 'inferred' } }))}>{choices.map(choice => <option key={choice} value={choice}>{choice}</option>)}</select> : <input disabled={locked} value={fact.value ?? ''} placeholder="Unknown — enter a value and confirm if accurate" onChange={e => setFacts(current => ({ ...current, [key]: { ...fact, value: e.target.value, status: 'inferred' } }))}/>}<select disabled={locked} value={fact.status} onChange={e => setFacts(current => ({ ...current, [key]: { ...fact, status: e.target.value as Fact['status'] } }))}><option value="unknown">Unknown</option><option value="inferred">Inferred</option><option value="user_confirmed">I confirm this fact</option><option value="verified" disabled>Verified by analyzer</option></select>{fact.evidence && <small>{fact.status} · {fact.evidence}</small>}</label> })}</div>
    <button className="filter-button" disabled={busy} onClick={() => void saveFacts()}>Save game information</button>
    <div className="listing-toolbar"><label>Language <select value={locale} onChange={e => setLocale(e.target.value)}><option value="en-US">English (US)</option><option value="en-GB">English (UK)</option><option value="hi-IN" disabled={mode === 'mock'}>Hindi (India)</option><option value="ta-IN" disabled={mode === 'mock'}>Tamil (India)</option><option value="es-ES" disabled={mode === 'mock'}>Spanish</option><option value="fr-FR" disabled={mode === 'mock'}>French</option></select></label><button className="primary-button" disabled={busy} onClick={() => void generate()}>{busy ? 'Working…' : 'Generate listing'}</button></div>
    {mode === 'mock' && <small>Mock drafts are English only. Select an OpenAI provider to draft other locales.</small>}
    {jobs.length > 0 && <div className="listing-history generation-history"><strong>Generation history</strong>{jobs.map(job => <span key={job.id} className="generation-row">{job.status} · {job.mode}/{job.model} · {job.usage_reported ? `${job.input_tokens + job.output_tokens} provider-reported tokens` : job.mode === 'mock' ? 'no provider usage (mock)' : 'usage unavailable'} · ${job.cost_usd.toFixed(6)}{job.cost_is_estimate ? ' estimated cost' : ''}{job.error ? ` · ${job.error}` : ''}</span>)}</div>}
    {versions.length > 0 && <div className="listing-history"><strong>Version history</strong>{versions.map(item => <button key={item.id} className={`row-action ${selected?.id === item.id ? 'selected-version' : ''}`} onClick={() => choose(item)}>v{item.version_number} · {item.locale} · {item.approved ? 'approved draft' : 'editable draft'} · {new Date(item.created_at).toLocaleString()}</button>)}</div>}
    {selected && <><div className="section-heading"><div><h3>Listing preview and editor</h3><p>Draft v{selected.version_number} · {selected.source_commit_sha ? `commit ${selected.source_commit_sha}` : 'source commit unknown'} · never published</p></div></div>
      <div className="play-listing-preview"><small>GOOGLE PLAY LISTING PREVIEW · {selected.locale}</small><h2>{content.title || 'Application title'}</h2><strong>{content.short_description || 'Short description preview'}</strong><p>{content.full_description || 'Full description preview'}</p></div>
      {textArea('Title', 'title', 30)}{textArea('Short description', 'short_description', 80)}{textArea('Full description', 'full_description', 4000)}{textArea('Recommended category (suggestion)', 'category')}
      <label className="listing-field">ASO keywords <input value={content.keywords.join(', ')} onChange={e => edit({ keywords: e.target.value.split(',').map(v => v.trim()).filter(Boolean) })}/></label>
      <label className="listing-field">Suggested Google Play tags <input value={content.tags.join(', ')} onChange={e => edit({ tags: e.target.value.split(',').map(v => v.trim()).filter(Boolean) })}/><small>Suggestions only. Confirm the available taxonomy in Play Console.</small></label>
      <label className="listing-field">Feature highlights<textarea value={content.feature_highlights.join('\n')} onChange={e => edit({ feature_highlights: e.target.value.split('\n') })}/></label>
      <label className="listing-field">Screenshot captions<textarea value={content.screenshot_captions.join('\n')} onChange={e => edit({ screenshot_captions: e.target.value.split('\n') })}/></label>
      <label className="listing-field">Localization draft JSON<textarea rows={5} value={localizationText} onChange={e => { setLocalizationText(e.target.value); try { const value = JSON.parse(e.target.value) as Record<string, Record<string, string>>; edit({ localization_draft: value }); setLocalizationError('') } catch { setLocalizationError('Enter a valid locale-to-fields JSON object.') } }}/><small>{localizationError || 'Localized fields are checked for limits and unsupported claims.'}</small></label>
      {textArea('Release notes', 'release_notes')}
      <h3>Validation findings</h3>{selected.findings.map((finding, i) => <div className="notice" key={`${finding.code}-${i}`}>{finding.severity.toUpperCase()} · {finding.message}</div>)}{!selected.findings.length && <p>No deterministic issues detected. This is not a Google policy approval.</p>}
      <div className="listing-toolbar"><button className="filter-button" disabled={busy || selected.approved} onClick={() => void saveEdit()}>Save edits</button>{selected.approved && <button className="filter-button" disabled={busy} onClick={() => void createNewVersion()}>Create new version</button>}<button className="filter-button" disabled={busy} onClick={() => void exportListing()}>Export JSON</button>{hasWarnings && !selected.approved && <label><input type="checkbox" checked={acknowledgeWarnings} onChange={e => setAcknowledgeWarnings(e.target.checked)}/> I reviewed the validation warnings</label>}<button className="primary-button" disabled={busy || selected.approved || isDirty || selected.findings.some(f => f.severity === 'error') || (hasWarnings && !acknowledgeWarnings)} onClick={() => void approve()}>Approve draft</button></div>
    </>}
  </section>
}
