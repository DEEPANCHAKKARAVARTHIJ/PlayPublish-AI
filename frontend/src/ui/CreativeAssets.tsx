import { useEffect, useRef, useState } from 'react'

type Asset = { id: string; kind: string; sha256: string; size_bytes: number; approved: boolean; integrity_valid: boolean; provenance: { origin?: string; template?: string; capture_type?: string }; validation?: { valid: boolean; policy_status: string; findings: { code: string; severity: string; details: string }[] }; download_url: string }
type Props = {
  applicationId: string; applicationName: string; api: (path: string, init?: RequestInit) => Promise<Response>
  /** The dashboard gallery owns approval; this panel then shows no second, possibly stale, Approve control. */
  approvalInGallery?: boolean
  /** Changes whenever shared asset state changed elsewhere, so this panel reloads. */
  refreshToken?: number
  /** Called after this panel created or changed assets, so the shared gallery reloads. */
  onChanged?: () => void
}
type Device = { serial: string; profile: string; disposable: boolean }
const templates = ['minimal-arcade', 'colorful-casual', 'educational', 'neon-arcade', 'puzzle', 'clean-gameplay-showcase']

export default function CreativeAssets({ applicationId, applicationName, api, approvalInGallery = false, refreshToken = 0, onChanged }: Props) {
  const [assets, setAssets] = useState<Asset[]>([])
  const activeApplication = useRef(applicationId)
  activeApplication.current = applicationId
  const [kind, setKind] = useState('feature-graphic')
  const [template, setTemplate] = useState(templates[5])
  const [caption, setCaption] = useState('')
  const [color, setColor] = useState('#11283f')
  const [accent, setAccent] = useState('#35d4ad')
  const [locale, setLocale] = useState('en-US')
  const [fontScale, setFontScale] = useState(1)
  const [notice, setNotice] = useState('')
  const [device, setDevice] = useState('Checking Android SDK / ADB…')
  const [images, setImages] = useState<Record<string, string>>({})
  const objectUrls = useRef<string[]>([])
  const [devices, setDevices] = useState<Device[]>([])
  const [deviceSerial, setDeviceSerial] = useState('')
  const [apkArtifacts, setApkArtifacts] = useState<{ id: string; sha256: string; commit_sha: string }[]>([])
  const [apkId, setApkId] = useState('')
  const [scenarios, setScenarios] = useState<{ id: string; name: string; actions: unknown[] }[]>([])
  const [scenarioName, setScenarioName] = useState('New screenshot scenario')
  const [scenarioText, setScenarioText] = useState('[{"type":"launch"},{"type":"wait","seconds":2},{"type":"capture"}]')
  const [scenarioId, setScenarioId] = useState('')
  const [confirmPhysical, setConfirmPhysical] = useState(false)
  const [sourceAssetId, setSourceAssetId] = useState('')
  const [releaseManifests, setReleaseManifests] = useState<{ id: string; version_name: string; track: string; creative_asset_ids: string[] }[]>([])
  const [releaseManifestId, setReleaseManifestId] = useState('')
  const [deviceFrame, setDeviceFrame] = useState(false)
  const [captureRunning, setCaptureRunning] = useState(false)
  const [captureId, setCaptureId] = useState('')
  async function refresh() {
    const requestedFor = applicationId
    const stale = () => activeApplication.current !== requestedFor
    const [assetResponse, readyResponse, scenarioResponse, buildResponse, manifestResponse] = await Promise.all([api(`/applications/${applicationId}/assets`), api(`/applications/${applicationId}/assets/templates`), api(`/applications/${applicationId}/screenshot-scenarios`), api(`/applications/${applicationId}/builds`), api(`/applications/${applicationId}/google-play/manifests`)]);
    // Responses for an application the user has already switched away from are dropped.
    if (stale()) return
    if (assetResponse.ok) {
      const rows: Asset[] = await assetResponse.json(); if (stale()) return; setAssets(rows)
      const previews: Record<string, string> = {}
      for (const item of rows) { const response = await api(item.download_url); if (response.ok) previews[item.id] = URL.createObjectURL(await response.blob()) }
      if (stale()) { Object.values(previews).forEach(URL.revokeObjectURL); return }
      objectUrls.current.forEach(URL.revokeObjectURL)
      objectUrls.current = Object.values(previews)
      setImages(previews)
    }
    if (readyResponse.ok) { const result = await readyResponse.json(); const found = result.device_readiness.devices as Device[]; setDevices(found); setDevice(found.length ? `${found.length} device(s) found; select one below.` : result.device_readiness.message) }
    if (scenarioResponse.ok) { const rows = await scenarioResponse.json(); setScenarios(rows); if (rows.length && !scenarioId) setScenarioId(rows[0].id) }
    if (buildResponse.ok) { const rows = await buildResponse.json(); const artifacts = rows.flatMap((build: { commit_sha: string; artifacts: { id: string; sha256: string; type: string }[] }) => build.artifacts.filter(item => item.type === 'apk').map(item => ({ id: item.id, sha256: item.sha256, commit_sha: build.commit_sha }))); setApkArtifacts(artifacts) }
    if (manifestResponse.ok) { const rows = await manifestResponse.json(); setReleaseManifests(rows); if (rows.length && !releaseManifestId) setReleaseManifestId(rows[0].id) }
  }
  useEffect(() => { void refresh() }, [applicationId, refreshToken])
  useEffect(() => () => objectUrls.current.forEach(URL.revokeObjectURL), [])
  async function generate() {
    setNotice('Rendering deterministic local image…')
    const response = await api(`/applications/${applicationId}/assets/generate`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ kind, template, title: applicationName, caption, background: color, accent, locale, font_scale: fontScale, source_asset_id: sourceAssetId || undefined, device_frame: deviceFrame }) })
    if (!response.ok) { setNotice((await response.json()).detail ?? 'Asset generation failed'); return }
    setNotice('Generated image saved. This is a design asset, not a gameplay screenshot.'); await refresh(); onChanged?.()
  }
  async function approve(asset: Asset) {
    const response = await api(`/applications/${applicationId}/assets/${asset.id}/approve`, { method: 'POST' })
    setNotice(response.ok ? 'Asset approved against its SHA-256.' : (await response.json()).detail ?? 'Approval failed'); await refresh(); onChanged?.()
  }
  async function download(asset: Asset) {
    const response = await api(asset.download_url); if (!response.ok) { setNotice('Download integrity check failed.'); return }
    const link = document.createElement('a'); link.href = URL.createObjectURL(await response.blob()); link.download = `${asset.kind}-${asset.sha256.slice(0, 12)}.png`; link.click(); URL.revokeObjectURL(link.href)
  }
  async function saveScenario() {
    let actions: unknown[]
    try { actions = JSON.parse(scenarioText) } catch { setNotice('Scenario actions must be valid JSON.'); return }
    const response = await api(`/applications/${applicationId}/screenshot-scenarios`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name: scenarioName, actions }) })
    if (!response.ok) { setNotice((await response.json()).detail ?? 'Could not save screenshot scenario'); return }
    const row = await response.json(); setScenarios(items => [row, ...items]); setScenarioId(row.id); setNotice('Validated scenario saved.')
  }
  async function capture() {
    setCaptureRunning(true); setCaptureId(''); setNotice('Installing and verifying the selected APK…')
    try {
      const response = await api(`/applications/${applicationId}/screenshot-captures`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ scenario_id: scenarioId, artifact_id: apkId, device_serial: deviceSerial, confirm_physical_device: confirmPhysical }) })
      let result = await response.json()
      if (!response.ok) throw new Error(result.detail ?? 'Capture could not run')
      setCaptureId(result.id)
      const deadline = Date.now() + 240_000
      while (['queued', 'running'].includes(result.status) && Date.now() < deadline) {
        await new Promise(resolve => window.setTimeout(resolve, 1000))
        const statusResponse = await api(`/applications/${applicationId}/screenshot-captures/${result.id}`)
        if (statusResponse.ok) result = await statusResponse.json()
      }
      setNotice(`Capture ${result.status}; ${result.screenshots?.length ?? 0} actual screenshot(s) saved.${result.error_code ? ` · ${result.error_code}` : ''}`)
      await refresh(); onChanged?.()
    } catch (error) { setNotice(error instanceof Error ? error.message : 'Capture could not run') }
    finally { setCaptureRunning(false); setCaptureId('') }
  }
  async function cancelCapture() {
    if (!captureId) return
    const response = await api(`/applications/${applicationId}/screenshot-captures/${captureId}/cancel`, { method: 'POST' })
    setNotice(response.ok ? 'Capture cancellation requested.' : (await response.json()).detail ?? 'Could not cancel capture')
  }
  async function exportApproved() {
    if (!releaseManifestId) { setNotice('Select a release manifest that contains the assets to export.'); return }
    const response = await api(`/applications/${applicationId}/assets/export?manifest_id=${encodeURIComponent(releaseManifestId)}`)
    if (!response.ok) { setNotice((await response.json()).detail ?? 'Asset export failed'); return }
    const link = document.createElement('a'); link.href = URL.createObjectURL(await response.blob()); link.download = `playpublish-${applicationId}-assets.zip`; link.click(); URL.revokeObjectURL(link.href)
  }
  async function uploadSource(file?: File) {
    if (!file) return
    const form = new FormData(); form.append('file', file)
    const response = await api(`/applications/${applicationId}/assets/source`, { method: 'POST', body: form })
    setNotice(response.ok ? 'Source image stored separately.' : (await response.json()).detail ?? 'Source upload failed')
    if (response.ok) { await refresh(); onChanged?.() }
  }
  return <section className="apps-section">
    <div className="section-heading"><div><h3>Creative assets</h3><p>Deterministic local image processing. No paid image generation is used.</p></div></div>
    <div className="notice">Emulator readiness: {device} ADB capture installs only the selected APK package; unrelated apps are not uninstalled. Generated designs are never labeled gameplay.</div>
    <section className="build-controls"><h3>Screenshot scenario editor</h3><label>Connected device<select value={deviceSerial} onChange={event => setDeviceSerial(event.target.value)}><option value="">Select device</option>{devices.map(item => <option key={item.serial} value={item.serial}>{item.serial} · {item.profile}{item.disposable ? ' · disposable candidate' : ''}</option>)}</select></label><label>Verified build APK<select value={apkId} onChange={event => setApkId(event.target.value)}><option value="">Select APK</option>{apkArtifacts.map(item => <option key={item.id} value={item.id}>{item.commit_sha.slice(0, 12)} · SHA {item.sha256.slice(0, 8)}</option>)}</select></label><label>Saved scenario<select value={scenarioId} onChange={event => setScenarioId(event.target.value)}><option value="">Select scenario</option>{scenarios.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label><label>New scenario name<input maxLength={120} value={scenarioName} onChange={event => setScenarioName(event.target.value)} /></label><label>Structured actions JSON<textarea rows={5} value={scenarioText} onChange={event => setScenarioText(event.target.value)} /></label><div><button className="filter-button" onClick={() => void saveScenario()}>Validate and save scenario</button><button className="primary-button" disabled={!deviceSerial || !apkId || !scenarioId || captureRunning} onClick={() => void capture()}>{captureRunning ? 'Capture running…' : 'Run capture'}</button>{captureRunning && captureId && <button className="row-action" onClick={() => void cancelCapture()}>Cancel capture</button>}</div>{devices.find(item => item.serial === deviceSerial)?.profile === 'physical' && <label><input type="checkbox" checked={confirmPhysical} onChange={event => setConfirmPhysical(event.target.checked)} /> I explicitly selected this physical device. Only the selected app package may be installed; no app is uninstalled.</label>}</section>
    <div className="build-controls"><label>Asset type<select value={kind} onChange={event => setKind(event.target.value)}><option value="icon">App icon (512×512)</option><option value="feature-graphic">Feature graphic (1024×500)</option><option value="marketing-screenshot">Captioned marketing layout</option><option value="phone-screenshot">Phone screenshot canvas</option><option value="tablet-screenshot">Tablet screenshot canvas</option></select></label><label>Template<select value={template} onChange={event => setTemplate(event.target.value)}>{templates.map(item => <option key={item} value={item}>{item}</option>)}</select></label><label>Source artwork (optional)<select value={sourceAssetId} onChange={event => setSourceAssetId(event.target.value)}><option value="">Generated background</option>{assets.filter(item => item.kind === 'user-source').map(item => <option key={item.id} value={item.id}>Uploaded source · {item.sha256.slice(0, 8)}</option>)}</select></label><label>Upload image<input type="file" accept="image/png,image/jpeg,image/webp" onChange={event => void uploadSource(event.target.files?.[0])} /></label><label>Background color<input type="color" value={color} onChange={event => setColor(event.target.value)} /></label><label>Accent color<input type="color" value={accent} onChange={event => setAccent(event.target.value)} /></label><label>Font scale<input type="range" min="0.5" max="2" step="0.1" value={fontScale} onChange={event => setFontScale(Number(event.target.value))} /></label><label>Caption language<select value={locale} onChange={event => setLocale(event.target.value)}><option>en-US</option><option>en-GB</option><option>hi-IN</option><option>ta-IN</option><option>es-ES</option><option>fr-FR</option></select></label><label><input type="checkbox" checked={deviceFrame} onChange={event => setDeviceFrame(event.target.checked)} /> Optional device frame</label><label>Caption / localized copy<input maxLength={100} value={caption} onChange={event => setCaption(event.target.value)} placeholder="Optional caption" /></label><button className="primary-button" onClick={() => void generate()}>Generate asset</button></div>
    {notice && <div className="notice">{notice}</div>}
    <div className="section-heading"><h3>Asset history</h3><label>Release manifest<select value={releaseManifestId} onChange={event => setReleaseManifestId(event.target.value)}><option value="">Choose manifest</option>{releaseManifests.map(item => <option key={item.id} value={item.id}>{item.version_name} · {item.track} · {item.creative_asset_ids.length} asset(s)</option>)}</select></label><button className="filter-button" disabled={!releaseManifestId} onClick={() => void exportApproved()}>Export release assets</button></div><div className="app-list">{assets.map(asset => <article className="app-row" key={asset.id}>{images[asset.id] && <img src={images[asset.id]} alt={`${asset.kind} preview`} style={{ maxWidth: 240, maxHeight: 220, objectFit: 'contain' }} />}<div><strong>{asset.kind}</strong><p>{asset.provenance.origin} · {asset.provenance.template ?? 'original uploaded image'}</p><code>{asset.sha256.slice(0, 20)} · {asset.integrity_valid ? 'verified' : 'integrity error'}</code>{asset.validation && <p>{asset.validation.policy_status}</p>}</div><button className="row-action" onClick={() => void download(asset)}>Download</button>{asset.integrity_valid && !asset.approved && !approvalInGallery && <button className="row-action" onClick={() => void approve(asset)}>Approve</button>}{!asset.approved && approvalInGallery && <span className="muted">Approve in the gallery</span>}{asset.approved && <span>Approved ✓</span>}</article>)}</div>
    {!assets.length && <div className="empty-state">No creative assets yet.</div>}
  </section>
}


