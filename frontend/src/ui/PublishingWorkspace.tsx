import { useEffect, useState } from 'react'
import { Activity, AlertCircle, CheckCircle2, ShieldCheck } from 'lucide-react'

type Connection = { status: string; mode: string; package_name?: string; credential_configured?: boolean; connection_approved?: boolean; last_checked_at?: string | null; last_error_code?: string | null }
type Manifest = { id: string; package_name: string; commit_sha: string; version_code: number; version_name: string; track: string; fingerprint: string; approved: boolean; created_at: string }
type ManifestDetail = { id: string; manifest: Record<string, unknown>; fingerprint: string; approved: boolean; state: string; approval_fingerprints?: Record<string, string> }
type Job = { id: string; manifest_id: string; mode: string; operation: string; state: string; progress: string; error_code?: string | null }
type Choice = { id: string; label: string; commit_sha?: string; approved?: boolean; sha256?: string; kind?: string }
type Track = { track_id: string; payload: Record<string, unknown>; observed_at: string }
type ImagePreview = { id: string; before: Record<string, unknown>; after: Record<string, unknown>; mutation_performed: boolean; verification_status: string }
type Props = { applicationId: string; packageName: string | null; api: (path: string, init?: RequestInit) => Promise<Response> }

const APPROVALS = ['create_edit', 'validate_edit', 'reconcile', 'discover_tracks', 'upload_aab', 'listing_update', 'image_upload', 'track_update', 'abandon_edit', 'commit_edit']
const OPERATIONS = ['create_edit', 'discover_tracks', 'upload_aab', 'sync_listing', 'upload_image', 'update_track', 'validate_edit', 'commit_edit', 'abandon_edit', 'reconcile']

export default function PublishingWorkspace({ applicationId, packageName, api }: Props) {
  const [connection, setConnection] = useState<Connection | null>(null)
  const [manifests, setManifests] = useState<Manifest[]>([])
  const [jobs, setJobs] = useState<Job[]>([])
  const [selectedManifest, setSelectedManifest] = useState<ManifestDetail | null>(null)
  const [selectedJob, setSelectedJob] = useState<Job | null>(null)
  const [trackSnapshots, setTrackSnapshots] = useState<Track[]>([])
  const [packageInput, setPackageInput] = useState(packageName ?? '')
  const [mode, setMode] = useState('mock')
  const [manifestInputs, setManifestInputs] = useState({ artifact_id: '', analysis_report_id: '', listing_version_id: '', compliance_report_id: '', track: 'internal', release_notes: '{"en-US":""}' })
  const [approval, setApproval] = useState('create_edit')
  const [operation, setOperation] = useState('create_edit')
  const [editSessionId, setEditSessionId] = useState('')
  const [notice, setNotice] = useState('')
  const [connectionResult, setConnectionResult] = useState<Record<string, unknown> | null>(null)
  const [choices, setChoices] = useState<{ artifacts: Choice[]; analyses: Choice[]; listings: Choice[]; compliance: Choice[]; assets: Choice[] }>({ artifacts: [], analyses: [], listings: [], compliance: [], assets: [] })
  // Preselect the ordered, approved release selection made in the Creative Assets workspace.
  const [selectedAssetIds, setSelectedAssetIds] = useState<string[]>(() => { try { return JSON.parse(window.localStorage.getItem(`playpublish-release-assets-${applicationId}`) ?? '[]') } catch { return [] } })
  const [additionalListingIds, setAdditionalListingIds] = useState<string[]>([])
  const [locale, setLocale] = useState('en-US')
  const [imageType, setImageType] = useState('phoneScreenshots')
  const [imageOrder, setImageOrder] = useState(0)
  const [listingPreview, setListingPreview] = useState<{ id: string; diff: Record<string, { before: unknown; after: unknown }>; mutation_performed: boolean } | null>(null)
  const [imagePreview, setImagePreview] = useState<ImagePreview | null>(null)
  const [approvalPreview, setApprovalPreview] = useState<{ action: string; mode: string; operation_payload: Record<string, unknown>; fingerprint: string; external_change_preview: Record<string, unknown> } | null>(null)
  const [confirmNoUnrelatedChanges, setConfirmNoUnrelatedChanges] = useState(false)
  const [busy, setBusy] = useState(false)

  async function refresh() {
    const [c, m, j, builds, analyses, listingResponse, complianceResponse, assetResponse] = await Promise.all([
      api(`/applications/${applicationId}/google-play/connection`),
      api(`/applications/${applicationId}/google-play/manifests`),
      api(`/applications/${applicationId}/google-play/jobs`),
      api(`/applications/${applicationId}/builds`), api(`/applications/${applicationId}/analysis`),
      api(`/applications/${applicationId}/store-listing`), api(`/applications/${applicationId}/compliance`),
      api(`/applications/${applicationId}/assets`),
    ])
    if (c.ok) { const row: Connection = await c.json(); setConnection(row); setMode(row.mode ?? 'mock'); if (row.package_name) setPackageInput(row.package_name) }
    if (m.ok) setManifests(await m.json())
    if (j.ok) setJobs(await j.json())
    const [buildRows, analysisRows, listingData, complianceRows, assetRows] = await Promise.all([
      builds.ok ? builds.json() : [], analyses.ok ? analyses.json() : [], listingResponse.ok ? listingResponse.json() : { drafts: [] },
      complianceResponse.ok ? complianceResponse.json() : [], assetResponse.ok ? assetResponse.json() : [],
    ])
    setChoices({
      artifacts: buildRows.flatMap((build: { status: string; commit_sha: string; artifacts?: { id: string; type: string; sha256: string }[] }) => (build.artifacts ?? []).filter(item => item.type === 'aab').map(item => ({ id: item.id, label: `${item.type.toUpperCase()} · ${build.status} · ${build.commit_sha.slice(0, 10)} · ${item.sha256.slice(0, 8)}` }))),
      analyses: analysisRows.filter((item: { status: string; report?: unknown; report_id?: string | null }) => item.status === 'completed' && item.report && item.report_id).map((item: { report_id: string; commit_sha: string }) => ({ id: item.report_id, commit_sha: item.commit_sha, label: `${item.commit_sha.slice(0, 12)} · report ${item.report_id.slice(0, 8)}` })),
      listings: (listingData.drafts ?? []).flatMap((draft: { versions: { id: string; version_number: number; approved: boolean; source_commit_sha?: string }[] }) => draft.versions.filter(version => version.approved).map(version => ({ id: version.id, approved: version.approved, commit_sha: version.source_commit_sha, label: `v${version.version_number} · ${version.source_commit_sha?.slice(0, 10) ?? 'unknown commit'}` }))),
      compliance: complianceRows.filter((item: { approved_internally: boolean }) => item.approved_internally).map((item: { id: string; commit_sha: string; approved_internally: boolean }) => ({ id: item.id, commit_sha: item.commit_sha ?? undefined, approved: item.approved_internally, label: `${item.commit_sha?.slice(0, 12) ?? 'unknown commit'} · ${item.id.slice(0, 8)}` })),
      assets: assetRows.filter((item: { approved: boolean; integrity_valid: boolean }) => item.approved && item.integrity_valid).map((item: { id: string; kind: string; sha256: string }) => ({ id: item.id, kind: item.kind, sha256: item.sha256, label: `${item.kind} · ${item.sha256.slice(0, 10)}` })),
    })
  }
  useEffect(() => { void refresh() }, [applicationId])
  useEffect(() => {
    if (!selectedJob || !['queued', 'running'].includes(selectedJob.state)) return
    const timer = window.setInterval(async () => {
      const response = await api(`/applications/${applicationId}/google-play/jobs/${selectedJob.id}`)
      if (response.ok) { const updated: Job = await response.json(); setSelectedJob(updated); setJobs(rows => rows.map(row => row.id === updated.id ? updated : row)) }
    }, 1500)
    return () => window.clearInterval(timer)
  }, [applicationId, selectedJob?.id, selectedJob?.state])
  async function request(path: string, init: RequestInit, success: string) {
    setBusy(true); setNotice('')
    try {
      const response = await api(path, init)
      const value = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(value.detail ?? 'Publishing request failed')
      setNotice(success); await refresh(); return value
    } catch (error) { setNotice(error instanceof Error ? error.message : 'Publishing request failed'); return null }
    finally { setBusy(false) }
  }
  const json = (body: unknown): RequestInit => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  async function configure() { await request(`/applications/${applicationId}/google-play/connection`, { ...json({ package_name: packageInput, mode, credential_reference: mode === 'live' ? 'service_account_file_env' : null }), method: 'PUT' }, 'Connection configuration saved. No external request was made.') }
  async function approveConnection() { await request(`/applications/${applicationId}/google-play/connection/approve`, json({ package_name: packageInput, authorize_connection_test: true }), 'Connection test approval saved. No external request was made.') }
  async function testConnection() { const result = await request(`/applications/${applicationId}/google-play/connection/test`, json({}), 'Connection check finished. Review its reported status and evidence.'); if (result) { setConnectionResult(result); setNotice(`${result.status}: ${result.external_request_made ? 'Google Play was contacted' : 'no external request'}${result.capability_note ? ` · ${result.capability_note}` : ''}`) } }
  async function loadManifest(id: string) { const response = await api(`/applications/${applicationId}/google-play/manifests/${id}`); if (response.ok) setSelectedManifest(await response.json()) }
  async function createManifest() {
    let release_notes: Record<string, string>
    try { release_notes = JSON.parse(manifestInputs.release_notes) } catch { setNotice('Release notes must be valid JSON keyed by locale.'); return }
    const result = await request(`/applications/${applicationId}/google-play/manifests`, json({ ...manifestInputs, release_notes, creative_asset_ids: selectedAssetIds, additional_listing_version_ids: additionalListingIds.filter(id => id !== manifestInputs.listing_version_id), intended_status: 'draft' }), 'Manifest prepared locally after server-side release evidence checks.')
    if (result?.id) await loadManifest(result.id)
  }
  async function approveAction() {
    if (!selectedManifest) { setNotice('Load a release manifest before approving an action.'); return }
    const mappedOperation = approval === 'listing_update' ? 'sync_listing' : approval === 'image_upload' ? 'upload_image' : approval
    const operationPayload: Record<string, unknown> = {}
    if (mappedOperation !== 'create_edit') operationPayload.edit_session_id = editSessionId
    if (mappedOperation === 'sync_listing' && listingPreview) operationPayload.preview_id = listingPreview.id
    if (mappedOperation === 'upload_image') Object.assign(operationPayload, { preview_id: imagePreview?.id, asset_id: selectedAssetIds[0], locale, image_type: imageType, ordering_index: imageOrder })
    if (mappedOperation === 'update_track') operationPayload.track = String((selectedManifest.manifest as { track?: string }).track ?? manifestInputs.track)
    if (mappedOperation === 'commit_edit' && confirmNoUnrelatedChanges) operationPayload.confirm_no_unrelated_pending_changes = true
    if (mappedOperation !== 'create_edit' && !editSessionId) { setNotice('Provide the exact edit session before requesting this approval.'); return }
    if (mappedOperation === 'sync_listing' && !listingPreview) { setNotice('Prepare an exact listing before/after preview first.'); return }
    if (mappedOperation === 'upload_image' && !selectedAssetIds.length) { setNotice('Select an approved image asset first.'); return }
    if (mappedOperation === 'upload_image' && !imagePreview) { setNotice('Prepare an exact image order and synchronization preview first.'); return }
    if (mappedOperation === 'commit_edit' && !confirmNoUnrelatedChanges) { setNotice('Confirm that no unrelated Console changes should be submitted with this commit.'); return }
    if (!approvalPreview || approvalPreview.action !== approval || approvalPreview.mode !== mode || JSON.stringify(approvalPreview.operation_payload) !== JSON.stringify(operationPayload)) {
      const result = await request(`/applications/${applicationId}/google-play/manifests/${selectedManifest.id}/approval-preview`, json({ action: approval, mode, operation_payload: operationPayload, edit_session_id: operationPayload.edit_session_id ?? null, confirm_no_unrelated_pending_changes: confirmNoUnrelatedChanges }), 'Review the exact external change preview, then confirm the approval.')
      if (result?.fingerprint) setApprovalPreview({ action: approval, mode, operation_payload: operationPayload, fingerprint: result.fingerprint, external_change_preview: result.external_change_preview })
      return
    }
    const result = await request(`/applications/${applicationId}/google-play/manifests/${selectedManifest.id}/approve`, json({ action: approval, mode, operation_payload: approvalPreview.operation_payload, edit_session_id: approvalPreview.operation_payload.edit_session_id ?? null, external_change_preview: approvalPreview.external_change_preview, fingerprint: approvalPreview.fingerprint, acknowledge_action: true, developer_authorized: true, confirm_no_unrelated_pending_changes: confirmNoUnrelatedChanges }), 'Approval recorded for the exact displayed change. No external action was performed.')
    if (result) setApprovalPreview(null)
  }
  async function prepareJob() {
    if (!selectedManifest) { setNotice('Select a release manifest first.'); return }
    const result = await request(`/applications/${applicationId}/google-play/manifests/${selectedManifest.id}/jobs`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ mode }) }, 'Publishing job prepared.')
    if (result?.id) { setSelectedJob(result); setJobs(rows => [result, ...rows]) }
  }
  async function enqueueOperation() {
    if (!selectedJob) { setNotice('Prepare a publishing job first.'); return }
    const payload: Record<string, unknown> = {}
    if (operation !== 'create_edit') {
      if (!editSessionId) { setNotice('Provide the edit session ID returned by a completed create edit operation.'); return }
      payload.edit_session_id = editSessionId
    }
    if (operation === 'sync_listing') {
      if (!listingPreview) { setNotice('Preview the existing versus proposed listing before queueing a sync.'); return }
      payload.preview_id = listingPreview.id
    }
    if (operation === 'upload_image') {
      if (!selectedAssetIds.length) { setNotice('Select an approved asset in the release manifest first.'); return }
      if (!imagePreview) { setNotice('Preview existing and proposed image order before queueing.'); return }
      payload.preview_id = imagePreview.id
      payload.asset_id = selectedAssetIds[0]
      payload.locale = locale
      payload.image_type = imageType
      payload.ordering_index = imageOrder
    }
    if (operation === 'update_track') {
      payload.track = String((selectedManifest?.manifest as { track?: string } | undefined)?.track ?? manifestInputs.track)
    }
    if (operation === 'commit_edit' && confirmNoUnrelatedChanges) payload.confirm_no_unrelated_pending_changes = true
    const result = await request(`/applications/${applicationId}/google-play/jobs/${selectedJob.id}/operations`, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Idempotency-Key': crypto.randomUUID() }, body: JSON.stringify({ operation, payload }) }, `Operation queued: ${operation}.`)
    if (result?.id) { setSelectedJob(result); setJobs(rows => [result, ...rows]) }
  }
  async function inspectEdit() {
    if (!selectedJob) return
    const response = await api(`/applications/${applicationId}/google-play/jobs/${selectedJob.id}/edit`)
    if (response.ok) { const value = await response.json(); if (value.edit?.id) { setEditSessionId(value.edit.id); const tracks = await api(`/applications/${applicationId}/google-play/jobs/${selectedJob.id}/tracks`); if (tracks.ok) setTrackSnapshots(await tracks.json()) } setNotice(value.edit ? `Edit state: ${value.edit.state}; external edit ID is stored securely in the workspace.` : 'This job has no edit session yet.') }
  }
  async function previewListing() {
    if (!selectedJob) { setNotice('Select the create edit job first.'); return }
    const response = await api(`/applications/${applicationId}/google-play/jobs/${selectedJob.id}/listing-preview?locale=${encodeURIComponent(locale)}`, json({}))
    const value = await response.json().catch(() => ({}))
    if (!response.ok) { setNotice(value.detail ?? 'Could not prepare listing comparison.'); return }
    setListingPreview(value); setNotice('Listing comparison prepared. No external mutation was performed.')
  }
  async function previewImage() {
    if (!selectedJob || !editSessionId || !selectedAssetIds.length) { setNotice('Select an approved asset and edit session before preparing an image preview.'); return }
    const response = await api(`/applications/${applicationId}/google-play/jobs/${selectedJob.id}/image-preview`, json({ edit_session_id: editSessionId, asset_id: selectedAssetIds[0], locale, image_type: imageType, ordering_index: imageOrder }))
    const value = await response.json().catch(() => ({}))
    if (!response.ok) { setNotice(value.detail ?? 'Could not prepare image synchronization preview.'); return }
    setImagePreview(value); setApprovalPreview(null); setNotice(`Image order preview prepared (${value.verification_status}). No external mutation was performed.`)
  }
  async function downloadAudit() {
    const response = await api(`/applications/${applicationId}/google-play/audit`)
    if (!response.ok) { setNotice('Audit export failed.'); return }
    const blobUrl = URL.createObjectURL(await response.blob()); const link = document.createElement('a'); link.href = blobUrl; link.download = `playpublish-audit-${applicationId}.json`; link.click(); URL.revokeObjectURL(blobUrl)
  }
  return <section className="apps-section publishing-workspace">
    <div className="section-heading"><div><h3>Google Play Publishing</h3><p>Mock mode is the default. Live operations require backend credentials and fresh action specific approval.</p></div></div>
    {notice && <div className="notice"><AlertCircle size={16}/>{notice}</div>}
    <h4>Connection</h4>
    <div className="build-controls"><label>Package name<input value={packageInput} onChange={event => setPackageInput(event.target.value)} placeholder="com.example.game" /></label><label>Mode<select value={mode} onChange={event => setMode(event.target.value)}><option value="mock">Mock</option><option value="dry_run">Dry run</option><option value="live">Live (backend configured)</option></select></label><button className="filter-button" disabled={busy || !packageInput} onClick={() => void configure()}>Save connection</button></div>
    {connection && <div className="notice"><ShieldCheck size={16}/><span>{connection.status} · {connection.package_name ?? 'No package'} · {connection.mode} · credential configured: {connection.credential_configured ? 'yes' : 'no'} · last check: {connection.last_checked_at ?? 'never'}{connection.last_error_code ? ` · ${connection.last_error_code}` : ''}</span></div>}
    {connectionResult && <details><summary>Connection diagnostics</summary><pre className="build-log">{JSON.stringify(connectionResult, null, 2)}</pre></details>}
    {mode === 'live' && <div className="build-controls"><button className="filter-button" disabled={busy} onClick={() => void approveConnection()}>Approve temporary connection check</button><button className="filter-button" disabled={busy} onClick={() => void testConnection()}>Check API access</button><small>The live check creates and deletes a temporary Publishing API edit. It does not create cloud resources or change account settings.</small></div>}
    {mode !== 'live' && <button className="filter-button" disabled={busy || !connection} onClick={() => void testConnection()}>Run local/mock readiness check</button>}
    <h4>Immutable release manifest</h4>
    <div className="build-controls"><label>Signed AAB artifact<select value={manifestInputs.artifact_id} onChange={event => setManifestInputs({ ...manifestInputs, artifact_id: event.target.value })}><option value="">Select AAB</option>{choices.artifacts.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select></label><label>Analysis report<select value={manifestInputs.analysis_report_id} onChange={event => setManifestInputs({ ...manifestInputs, analysis_report_id: event.target.value })}><option value="">Select analysis</option>{choices.analyses.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select></label><label>Approved listing version<select value={manifestInputs.listing_version_id} onChange={event => setManifestInputs({ ...manifestInputs, listing_version_id: event.target.value })}><option value="">Select listing</option>{choices.listings.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select></label><label>Additional localized listings<select multiple aria-label="Additional localized listings" value={additionalListingIds} onChange={event => setAdditionalListingIds(Array.from(event.target.selectedOptions, option => option.value))}>{choices.listings.filter(item => item.id !== manifestInputs.listing_version_id).map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select><small>One approved version per locale, same commit.</small></label><label>Approved compliance report<select value={manifestInputs.compliance_report_id} onChange={event => setManifestInputs({ ...manifestInputs, compliance_report_id: event.target.value })}><option value="">Select compliance report</option>{choices.compliance.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select></label><label>Release assets<select multiple value={selectedAssetIds} onChange={event => setSelectedAssetIds(Array.from(event.target.selectedOptions, option => option.value))}>{choices.assets.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}</select><small>Only approved, integrity checked assets are listed.</small></label><label>Destination track<input value={manifestInputs.track} onChange={event => setManifestInputs({ ...manifestInputs, track: event.target.value })} /></label><label>Release notes JSON<textarea rows={2} value={manifestInputs.release_notes} onChange={event => setManifestInputs({ ...manifestInputs, release_notes: event.target.value })}/></label><button className="primary-button" disabled={busy || !manifestInputs.artifact_id || !manifestInputs.analysis_report_id || !manifestInputs.listing_version_id || !manifestInputs.compliance_report_id} onClick={() => void createManifest()}>Validate and prepare manifest</button></div>
    <p className="muted-note">Server validation binds exact commit, AAB checksum/signature, approved listing, selected assets and current compliance evidence. Unknown metadata blocks manifest creation.</p>
    {manifests.length > 0 && <label>Release manifest<select value={selectedManifest?.id ?? ''} onChange={event => void loadManifest(event.target.value)}><option value="">Select manifest</option>{manifests.map(item => <option value={item.id} key={item.id}>{item.version_name} ({item.version_code}) · {item.track} · {item.commit_sha.slice(0, 10)} · {item.approved ? 'approved internally' : 'prepared locally'}</option>)}</select></label>}
    {selectedManifest && <div className="notice"><CheckCircle2 size={16}/><span>{selectedManifest.state} · fingerprint <code>{selectedManifest.fingerprint}</code> · {String((selectedManifest.manifest as { package_name?: string }).package_name ?? '')}</span></div>}
    <div className="build-controls"><label>Action requiring fresh approval<select value={approval} onChange={event => { setApproval(event.target.value); setApprovalPreview(null) }}>{APPROVALS.map(item => <option key={item}>{item}</option>)}</select></label>{approval === 'commit_edit' && <label><input type="checkbox" checked={confirmNoUnrelatedChanges} onChange={event => { setConfirmNoUnrelatedChanges(event.target.checked); setApprovalPreview(null) }}/> I confirm no unrelated Console changes should be submitted with this commit</label>}<button className="filter-button" disabled={busy || !selectedManifest} onClick={() => void approveAction()}>{approvalPreview?.action === approval ? 'Confirm displayed approval' : 'Preview exact approval'}</button><button className="filter-button" disabled={busy || !selectedManifest} onClick={() => void prepareJob()}>Prepare publishing job</button></div>
    {approvalPreview && <details open><summary>Exact external change preview · {approvalPreview.action} · {approvalPreview.mode}</summary><pre className="build-log">{JSON.stringify(approvalPreview.external_change_preview, null, 2)}</pre><p>Fingerprint <code>{approvalPreview.fingerprint}</code>. Confirming records approval only; it does not contact Google Play.</p></details>}
    <h4>Publishing operations</h4><div className="build-controls"><label>Operation<select value={operation} onChange={event => setOperation(event.target.value)}>{OPERATIONS.map(item => <option key={item}>{item}</option>)}</select></label>{operation !== 'create_edit' && <label>Stored edit session ID<input value={editSessionId} onChange={event => { setEditSessionId(event.target.value); setApprovalPreview(null); setImagePreview(null) }} /></label>}{['sync_listing', 'upload_image'].includes(operation) && <label>Locale<input value={locale} onChange={event => { setLocale(event.target.value); setImagePreview(null); setApprovalPreview(null) }} /></label>}{operation === 'upload_image' && <><label>Image type<select value={imageType} onChange={event => { setImageType(event.target.value); setImagePreview(null); setApprovalPreview(null) }}>{['icon', 'featureGraphic', 'phoneScreenshots', 'sevenInchScreenshots', 'tenInchScreenshots', 'tvScreenshots', 'wearScreenshots'].map(item => <option key={item}>{item}</option>)}</select></label><label>Screenshot order<input type="number" min={0} max={20} value={imageOrder} onChange={event => { setImageOrder(Number(event.target.value)); setImagePreview(null); setApprovalPreview(null) }} /></label><button className="filter-button" disabled={busy || !selectedJob} onClick={() => void previewImage()}>Preview image sync and order</button></>}{operation === 'sync_listing' && <button className="filter-button" disabled={busy || !selectedJob} onClick={() => void previewListing()}>Preview listing diff</button>}<button className="primary-button" disabled={busy || !selectedJob || ['queued', 'running'].includes(selectedJob.state)} onClick={() => void enqueueOperation()}>Queue operation</button><button className="filter-button" disabled={!selectedJob} onClick={() => void inspectEdit()}>Inspect edit session</button></div>
    {listingPreview && <details open><summary>Existing versus proposed listing · mutation performed: {String(listingPreview.mutation_performed)}</summary><pre className="build-log">{JSON.stringify(listingPreview.diff, null, 2)}</pre></details>}
    {imagePreview && <details open><summary>Existing versus proposed image order · {imagePreview.verification_status} · mutation performed: {String(imagePreview.mutation_performed)}</summary><pre className="build-log">{JSON.stringify({ before: imagePreview.before, after: imagePreview.after }, null, 2)}</pre></details>}
    {selectedJob && <div className="notice"><Activity size={16}/>{selectedJob.mode.toUpperCase()} · {selectedJob.operation} · {selectedJob.state} · {selectedJob.progress}{selectedJob.error_code ? ` · ${selectedJob.error_code}` : ''}</div>}
    {trackSnapshots.length > 0 && <><h4>Discovered release tracks</h4>{trackSnapshots.map(item => <div key={item.track_id} className="notice"><span>{item.track_id} · {JSON.stringify(item.payload.releases ?? [])} · {item.payload.simulated ? 'simulated snapshot' : 'observed from Google Play'}</span></div>)}</>}
    {jobs.length > 0 && <><h4>Publishing history</h4>{jobs.map(job => <button key={job.id} className="row-action" onClick={() => setSelectedJob(job)}>{job.mode} · {job.operation} · {job.state} · {job.id.slice(0, 8)}</button>)}</>}
    <button className="filter-button" onClick={() => void downloadAudit()}>Export sanitized audit report</button>
    <div className="notice"><ShieldCheck size={16}/><span>State labels distinguish local preparation, internal approval, edit validation, commit and Google review. Mock results are simulated and never indicate an actual upload or publication.</span></div>
  </section>
}
