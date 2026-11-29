import { useEffect, useState } from 'react'
import { AlertTriangle, CheckCircle2, FileText, ShieldCheck } from 'lucide-react'

type ComplianceReport = {
  id: string
  readiness: string
  commit_sha: string | null
  build_artifact_sha256: string | null
  readiness_details: { missing: string[]; contradictions?: string[]; internal_approval_is_not_play_approval: boolean }
  evidence: { category: string; value: string; source_file: string | null; evidence: string; confidence: string; verification_status: string }[]
  questionnaires: Record<string, Record<string, unknown>>
  confirmations: Record<string, { value: unknown; evidence: string }>
  privacy_policy: { version: number; markdown: string } | null
  policy_sources: { title: string; url: string; retrieved_date: string; policy_version: string | null }[]
  approved_internally: boolean
  approval_stale: boolean
  sdk_disclosures?: { sdk_name: string; status: string; payload: Record<string, unknown> }[]
}
type ReleaseArtifact = { id: string; sha256: string; type: string; variant: string; commit_sha: string; status: string }

export default function ComplianceWorkspace({ applicationId, api }: { applicationId: string; api: (path: string, init?: RequestInit) => Promise<Response> }) {
  const [report, setReport] = useState<ComplianceReport | null>(null)
  const [history, setHistory] = useState<ComplianceReport[]>([])
  const [releaseArtifacts, setReleaseArtifacts] = useState<ReleaseArtifact[]>([])
  const [releaseArtifactId, setReleaseArtifactId] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [developer, setDeveloper] = useState('')
  const [contact, setContact] = useState('')
  const [dataPractices, setDataPractices] = useState('')
  const [ages, setAges] = useState('')
  const [url, setUrl] = useState('')
  const [urlStatus, setUrlStatus] = useState('')
  const [collectionAnswer, setCollectionAnswer] = useState('')
  const [sharingAnswer, setSharingAnswer] = useState('')
  const [dataCategories, setDataCategories] = useState<Record<string, { collection?: unknown; sharing?: unknown; purposes?: unknown; optional_or_required?: unknown }>>({})
  const [policyText, setPolicyText] = useState('')
  const [reviewerInstructions, setReviewerInstructions] = useState('')
  const [aiSuggestions, setAiSuggestions] = useState<{ field: string; suggested_text: string; verification_status: string; requires_human_review: boolean }[]>([])

  async function load() {
    const [response, buildsResponse] = await Promise.all([api(`/applications/${applicationId}/compliance`), api(`/applications/${applicationId}/builds`)])
    if (buildsResponse.ok) {
      const builds = await buildsResponse.json()
      setReleaseArtifacts(builds.filter((job: { status: string; artifact_type: string }) => job.status === 'completed' && job.artifact_type === 'aab').flatMap((job: { variant: string; commit_sha: string; status: string; artifacts: { id: string; type: string; sha256: string }[] }) => job.artifacts.filter(artifact => artifact.type === 'aab').map(artifact => ({ ...artifact, variant: job.variant, commit_sha: job.commit_sha, status: job.status }))))
    }
    if (response.ok) {
      const rows: ComplianceReport[] = await response.json()
      setHistory(rows)
      if (rows.length) {
        setReport(rows[0])
        setCollectionAnswer(String(rows[0].questionnaires.data_safety?.collection ?? ''))
        setSharingAnswer(String(rows[0].questionnaires.data_safety?.sharing ?? ''))
        setDataCategories((rows[0].questionnaires.data_safety?.data_categories as Record<string, { collection?: unknown; sharing?: unknown; purposes?: unknown; optional_or_required?: unknown }> | undefined) ?? {})
        setPolicyText(rows[0].privacy_policy?.markdown ?? '')
        setDeveloper(String(rows[0].confirmations.developer_name?.value ?? ''))
        setContact(String(rows[0].confirmations.privacy_contact?.value ?? ''))
        setDataPractices(String(rows[0].confirmations.data_practices?.value ?? ''))
        setUrl(String(rows[0].confirmations.privacy_policy_url?.value ?? ''))
        setAges(Array.isArray(rows[0].questionnaires.target_audience?.intended_age_groups) ? (rows[0].questionnaires.target_audience.intended_age_groups as string[]).join(', ') : '')
        setReviewerInstructions(String(rows[0].questionnaires.app_access?.reviewer_instructions ?? ''))
        setAiSuggestions((rows[0].questionnaires.data_safety?.ai_suggestions as typeof aiSuggestions | undefined) ?? [])
      }
    }
  }
  useEffect(() => { void load() }, [applicationId])

  async function createDraft() {
    setBusy(true); setMessage('')
    try {
      const response = await api(`/applications/${applicationId}/compliance`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ build_artifact_id: releaseArtifactId || undefined }) })
      if (!response.ok) throw new Error((await response.json()).detail ?? 'Could not create compliance draft')
      const created: ComplianceReport = await response.json()
      setReport(created); setHistory(items => [created, ...items.filter(item => item.id !== created.id)])
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Request failed') } finally { setBusy(false) }
  }
  async function saveQuestionnaire(kind: string, answers: Record<string, unknown>) {
    if (!report) return
    setBusy(true)
    try {
      const response = await api(`/applications/${applicationId}/compliance/${report.id}/questionnaires/${kind}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ answers }) })
      if (!response.ok) throw new Error((await response.json()).detail ?? 'Could not save questionnaire')
      setReport(await response.json()); setMessage('Saved. This remains a draft pending evidence and confirmation.')
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Request failed') } finally { setBusy(false) }
  }
  async function confirm(fact: string, value: unknown, evidence: string) {
    if (!report || evidence.trim().length < 5) { setMessage('Add the basis for this developer confirmation.'); return }
    const response = await api(`/applications/${applicationId}/compliance/${report.id}/confirmations/${fact}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ value, evidence }) })
    if (response.ok) setReport(await response.json())
    else setMessage((await response.json()).detail ?? 'Could not save confirmation')
  }
  async function generatePolicy() {
    if (!report) return
    const response = await api(`/applications/${applicationId}/compliance/${report.id}/privacy-policy`, { method: 'POST' })
    if (response.ok) { const created = await response.json(); setPolicyText(created.markdown); await load(); setMessage('Editable policy draft created. Replace every unresolved placeholder before hosting.') }
    else setMessage((await response.json()).detail ?? 'Could not prepare policy')
  }
  async function savePolicy() {
    if (!report?.privacy_policy) return
    const response = await api(`/applications/${applicationId}/compliance/${report.id}/privacy-policy/${report.privacy_policy.version}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ markdown: policyText }) })
    if (response.ok) { await load(); setMessage('A new immutable privacy policy version was saved.') }
    else setMessage((await response.json()).detail ?? 'Could not save policy draft')
  }
  async function downloadExport(format: 'json' | 'markdown' | 'html') {
    if (!report) return
    const response = await api(`/applications/${applicationId}/compliance/${report.id}/export?format=${format}`)
    if (!response.ok) { setMessage('Report export failed.'); return }
    const blobUrl = URL.createObjectURL(await response.blob())
    const link = document.createElement('a'); link.href = blobUrl; link.download = `compliance-${report.id}.${format === 'markdown' ? 'md' : format}`; link.click(); URL.revokeObjectURL(blobUrl)
  }
  async function prepareAiRecommendations() {
    if (!report) return
    const response = await api(`/applications/${applicationId}/compliance/${report.id}/ai-recommendations`, { method: 'POST', headers: { 'Idempotency-Key': crypto.randomUUID() } })
    const result = await response.json()
    if (!response.ok) { setMessage(result.detail ?? 'Could not prepare AI suggestions'); return }
    setAiSuggestions(result.suggestions ?? [])
    setMessage(`Suggestions prepared in ${result.mode} mode. They remain unverified and are not answers.`)
  }
  async function approveInternally() {
    if (!report) return
    const response = await api(`/applications/${applicationId}/compliance/${report.id}/approve`, { method: 'POST' })
    const result = await response.json()
    if (!response.ok) { setMessage(result.detail ?? 'Internal approval is not available'); return }
    setReport(result); setMessage('Approved internally. This is not Google Play approval.')
  }
  async function checkUrl() {
    if (!report) return
    setUrlStatus('Checking public URLâ€¦')
    const response = await api(`/applications/${applicationId}/compliance/${report.id}/privacy-policy/check-url?url=${encodeURIComponent(url)}`, { method: 'POST' })
    const result = await response.json()
    setUrlStatus(result.accessible ? `Reachable (${result.status})${result.pdf_rejected ? ' Â· PDF is not accepted' : ''}` : result.reason ?? 'URL check failed')
  }
  if (!report) return <section className="apps-section"><div className="section-heading"><div><h3>Compliance preparation</h3><p>Evidence-bound drafts only. No Google Play submission or certification.</p></div></div><p>Start with the most recent Android static analysis. Unknown data practices and target ages remain unanswered.</p><label>Release artifact (optional)<select value={releaseArtifactId} onChange={e => setReleaseArtifactId(e.target.value)}><option value="">No release selected</option>{releaseArtifacts.map(item => <option key={item.id} value={item.id}>{item.variant} Â· {item.commit_sha.slice(0, 12)} Â· {item.sha256.slice(0, 12)}</option>)}</select></label><button className="primary-button" disabled={busy} onClick={() => void createDraft()}><ShieldCheck size={16}/> Create compliance draft</button>{history.map(item => <button key={item.id} className="row-action" onClick={() => setReport(item)}>Open {item.commit_sha?.slice(0, 12) ?? 'unbound'} Â· {item.readiness.replaceAll('_', ' ')}</button>)}{message && <div className="notice">{message}</div>}</section>

  const audience = report.questionnaires.target_audience ?? {}
  const dataSafety = report.questionnaires.data_safety ?? {}
  const content = report.questionnaires.content_rating ?? {}
  const access = report.questionnaires.app_access ?? {}
  return <div className="compliance-workspace">
    <section className="apps-section"><div className="section-heading"><div><div className="eyebrow">COMPLIANCE WORKSPACE</div><h3>Readiness: {report.readiness.replaceAll('_', ' ')}</h3><p>Commit {report.commit_sha ?? 'unknown'}{report.build_artifact_sha256 ? ` Â· build ${report.build_artifact_sha256.slice(0, 12)}` : ''}</p></div><span className="status-badge"><i/>{report.approved_internally ? 'Approved internally' : 'Draft'}</span></div><div className="notice"><AlertTriangle size={16}/><span>Internal preparation is not Google Play approval. Static analysis does not prove complete data practices.</span></div>{report.readiness_details.missing.map(item => <div className="notice" key={item}><AlertTriangle size={16}/>{item}</div>)}{report.readiness_details.contradictions?.map(item => <div className="notice" key={item}><AlertTriangle size={16}/>{item}</div>)}{report.approval_stale && <div className="notice"><AlertTriangle size={16}/>Approval is stale because its evidence changed.</div>}<button className="filter-button" disabled={report.readiness !== 'ready_for_submission_review'} onClick={() => void approveInternally()}>Approve internally for submission review</button></section>
    <section className="apps-section"><h3>Android evidence</h3>{report.evidence.length ? report.evidence.map((item, i) => <div className="app-row" key={`${item.category}-${item.value}-${i}`}><strong>{item.category}</strong><span>{item.value}</span><small>{item.verification_status} Â· confidence {item.confidence} Â· {item.source_file ?? 'No source file'}</small><small>{item.evidence}</small></div>) : <p>No analyzed Android report is bound. Run static analysis first.</p>}</section>
    <section className="apps-section"><h3>Third-party SDK disclosure</h3>{report.sdk_disclosures?.length ? report.sdk_disclosures.map(sdk => <div className="app-row" key={sdk.sdk_name}><strong>{sdk.sdk_name}</strong><span>{String(sdk.payload.data_practices ?? 'unknown')}</span><small>{sdk.status} Â· Verify collection, sharing, purposes, retention, and deletion with the SDK provider.</small></div>) : <p>No listed SDK family was detected in static dependency evidence. This does not establish that data is not collected.</p>}</section>
    <section className="apps-section"><h3>Data Safety draft</h3><p>Third-party SDK data practices are unknown until verified. Absence of detected SDKs does not mean â€œno data collected.â€</p><details><summary>Review data categories and sharing</summary><div className="data-category-list">{Object.entries(dataCategories).map(([category, answer]) => <div className="app-row" key={category}><strong>{category}</strong><label>Collected<select value={String(answer.collection ?? '')} onChange={e => setDataCategories(current => ({ ...current, [category]: { ...current[category], collection: e.target.value || null } }))}><option value="">Unknown</option><option value="yes">Yes</option><option value="no">No</option></select></label><label>Shared<select value={String(answer.sharing ?? '')} onChange={e => setDataCategories(current => ({ ...current, [category]: { ...current[category], sharing: e.target.value || null } }))}><option value="">Unknown</option><option value="yes">Yes</option><option value="no">No</option></select></label><label>Purposes<input value={Array.isArray(answer.purposes) ? answer.purposes.join(', ') : ''} onChange={e => setDataCategories(current => ({ ...current, [category]: { ...current[category], purposes: e.target.value.split(',').map(item => item.trim()).filter(Boolean) } }))} placeholder="Comma-separated"/></label><label>Optional or required<select value={String(answer.optional_or_required ?? '')} onChange={e => setDataCategories(current => ({ ...current, [category]: { ...current[category], optional_or_required: e.target.value || null } }))}><option value="">Unknown</option><option value="optional">Optional</option><option value="required">Required</option><option value="not_applicable">Not applicable</option></select></label></div>)}</div></details><div className="form-grid"><label>Encryption in transit, retention, deletion and exemptions<textarea value={collectionAnswer} onChange={e => setCollectionAnswer(e.target.value)} placeholder="Unknown until reviewed"/></label><label>SDK data practices and other evidence<textarea value={sharingAnswer} onChange={e => setSharingAnswer(e.target.value)}/></label></div><button className="filter-button" disabled={busy} onClick={() => void saveQuestionnaire('data_safety', { ...dataSafety, data_categories: dataCategories, collection: collectionAnswer || null, sharing: sharingAnswer || null, human_reviewed: true })}>Save Data Safety answers</button><button className="filter-button" onClick={() => void prepareAiRecommendations()}>Prepare AI recommendations</button>{aiSuggestions.map((suggestion, index) => <div className="notice" key={`${suggestion.field}-${index}`}><AlertTriangle size={16}/>{suggestion.field}: {suggestion.suggested_text} Â· {suggestion.verification_status} Â· human review required</div>)}</section>
    <section className="apps-section"><h3>Developer-confirmed facts</h3><div className="form-grid"><label>Developer or company<input value={developer} onChange={e => setDeveloper(e.target.value)} /></label><label>Privacy contact<input value={contact} onChange={e => setContact(e.target.value)} /></label><label>Actual data practices<textarea value={dataPractices} onChange={e => setDataPractices(e.target.value)} placeholder="Include collection, sharing, purposes, retention and deletion based on your implementation and SDKs."/></label></div><button className="filter-button" onClick={() => void confirm('developer_name', developer, 'Confirmed by the application owner in the compliance workspace')}>Confirm developer identity</button> <button className="filter-button" onClick={() => void confirm('privacy_contact', contact, 'Confirmed by the application owner in the compliance workspace')}>Confirm privacy contact</button> <button className="filter-button" onClick={() => void confirm('data_practices', dataPractices, 'Owner review of application behavior and third-party SDK disclosures')}>Confirm data practices</button></section>
    <section className="apps-section"><h3>Privacy policy</h3><button className="primary-button" onClick={() => void generatePolicy()}><FileText size={16}/> Generate editable policy draft</button><div className="form-grid"><label>Public HTTPS policy URL<input value={url} onChange={e => setUrl(e.target.value)} placeholder="https://example.org/privacy"/></label><button className="filter-button" onClick={() => void checkUrl()}>Check hosting URL</button></div>{urlStatus && <p>{urlStatus}</p>}{urlStatus.startsWith('Reachable (') && !urlStatus.includes('PDF is not accepted') && <button className="filter-button" onClick={() => void confirm('privacy_policy_hosting_reviewed', true, 'Owner confirms this page is globally accessible, non-geofenced, and not user-editable.')}>Confirm global accessibility and non-editable hosting</button>}{report.privacy_policy && <><p>Version {report.privacy_policy.version} Â· editable draft</p><label className="listing-field">Privacy policy Markdown<textarea rows={16} value={policyText} onChange={e => setPolicyText(e.target.value)}/></label><button className="filter-button" onClick={() => void savePolicy()}>Save as new version</button><div className="form-grid"><button className="row-action" onClick={() => void downloadExport('markdown')}>Export Markdown</button><button className="row-action" onClick={() => void downloadExport('html')}>Export HTML report</button><button className="row-action" onClick={() => void downloadExport('json')}>Export JSON report</button></div></>}</section>
    <section className="apps-section"><h3>Target audience and Families review</h3><p>Animal Sound Safariâ€™s educational animal theme does not establish its intended age group. Owner confirmation is required.</p><label>Intended ages<input value={ages} onChange={e => setAges(e.target.value)} placeholder="Choose and explain intended age groups"/></label><div className="form-grid"><label>Child-directed?<select value={String(audience.child_directed ?? '')} onChange={e => void saveQuestionnaire('target_audience', { ...audience, child_directed: e.target.value === '' ? null : e.target.value === 'true' })}><option value="">Unknown</option><option value="true">Yes</option><option value="false">No</option></select></label><label>Mixed audience?<select value={String(audience.mixed_audience ?? '')} onChange={e => void saveQuestionnaire('target_audience', { ...audience, mixed_audience: e.target.value === '' ? null : e.target.value === 'true' })}><option value="">Unknown</option><option value="true">Yes</option><option value="false">No</option></select></label>{['educational', 'ads_sdk_restrictions', 'parental_controls', 'external_links', 'purchases', 'user_generated_content'].map(key => <label key={key}>{key.replaceAll('_', ' ')}<select value={String(audience[key] ?? '')} onChange={e => void saveQuestionnaire('target_audience', { ...audience, [key]: e.target.value || null })}><option value="">Unknown</option><option value="yes">Yes</option><option value="no">No</option><option value="not_applicable">Not applicable</option></select></label>)}</div><button className="filter-button" onClick={() => void saveQuestionnaire('target_audience', { ...audience, intended_age_groups: ages.split(',').map(x => x.trim()).filter(Boolean), owner_confirmed: true })}>Confirm audience</button></section>
    <section className="apps-section"><h3>Content rating and declarations</h3><div className="form-grid">{Object.keys(content).map(key => <label key={key}>{key.replaceAll('_', ' ')}<select value={String(content[key] ?? '')} onChange={e => void saveQuestionnaire('content_rating', { ...content, [key]: e.target.value || null })}><option value="">Unknown</option><option value="no">No</option><option value="yes">Yes</option><option value="review">Needs review</option></select></label>)}{['contains_ads', 'login_required', 'account_creation', 'account_deletion', 'sensitive_permissions', 'financial_features', 'health_features', 'government_affiliation', 'external_review_access', 'other_requirements'].map(key => <label key={key}>{key.replaceAll('_', ' ')}<select value={String(access[key] ?? '')} onChange={e => void saveQuestionnaire('app_access', { ...access, [key]: e.target.value || null })}><option value="">Unknown</option><option value="yes">Yes</option><option value="no">No</option><option value="not_applicable">Not applicable</option></select></label>)}</div><label className="listing-field">Reviewer access instructions â€” do not enter credentials<textarea value={reviewerInstructions} onChange={e => setReviewerInstructions(e.target.value)} onBlur={() => void saveQuestionnaire('app_access', { ...access, reviewer_instructions: reviewerInstructions })}/></label><small>Rating answers are drafts. The official IARC rating comes only from the authorized process. Reviewer credentials are never stored or sent to AI.</small></section>
    <section className="apps-section"><h3>Official policy references</h3>{report.policy_sources.map(source => <div className="app-row" key={source.url}><a href={source.url} target="_blank" rel="noreferrer">{source.title}</a><small>Retrieved {source.retrieved_date} Â· version {source.policy_version ?? 'not stated by source'}</small></div>)}<button className="filter-button" onClick={() => void downloadExport('json')}><CheckCircle2 size={15}/> Export JSON readiness report</button></section>
    <section className="apps-section"><h3>Compliance version history</h3>{history.map(item => <button className="row-action" key={item.id} onClick={() => setReport(item)}>{item.commit_sha?.slice(0, 12) ?? 'unknown commit'} Â· {item.readiness.replaceAll('_', ' ')} Â· {item.id.slice(0, 8)}</button>)}</section>
    {message && <div className="notice">{message}</div>}
  </div>
}

