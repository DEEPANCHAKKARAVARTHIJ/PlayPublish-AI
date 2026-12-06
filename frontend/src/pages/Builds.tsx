import { useState } from 'react'
import type { FormEvent } from 'react'
import { Download, Hammer, Square } from 'lucide-react'
import { downloadBlob, getJson, sendJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import { Card, EmptyState, ErrorState, KeyValues, Loading, NoApplication, Notice, PageHeader, Sha, StatusBadge, formatTime } from '../app/ui'

type Artifact = { id: string; type: string; sha256: string; size_bytes: number; signed: boolean; validation: Record<string, unknown> }
export type Build = {
  id: string; branch: string; commit_sha: string; module_path: string; variant: string; artifact_type: string; sign_release: boolean
  signing_profile_id: string | null; status: string; progress: string; error_category: string | null; error: string | null
  log: string; heartbeat_at: string | null; artifacts: Artifact[]
}
type Environment = { java: { available: boolean; version: string | null }; android_sdk: { available: boolean; platform_versions: string[] }; docker_worker: { docker_available: boolean; image_configured: boolean }; compatibility: string[] }
type Profile = { id: string; name: string; test_only: boolean; production_approved: boolean; keystore_configured?: boolean; certificate_sha256?: string | null; expected_upload_certificate_sha256?: string | null }

const VALIDATION_LABELS: [string, string][] = [
  ['structural_validation', 'Structural validation'], ['bundletool_validation', 'bundletool validation'],
  ['signature_status', 'Signature'], ['certificate_sha256', 'Signing certificate SHA-256'],
  ['native_library_compatibility', 'Native libraries'], ['publishing_eligibility', 'Publishing eligibility'],
  ['application_id', 'Validated package'], ['version_code', 'Version code'], ['version_name', 'Version name'],
]

export function ArtifactValidation({ artifact }: { artifact: Artifact }) {
  const validation = artifact.validation ?? {}
  return (
    <KeyValues items={VALIDATION_LABELS.map(([key, label]) => {
      const value = validation[key]
      if (key === 'certificate_sha256') return [label, <Sha value={typeof value === 'string' ? value : null} length={24} />]
      if (value === undefined || value === null || value === '') return [label, <StatusBadge state="unknown" label="not reported" />]
      return [label, typeof value === 'string' && /passed|signed|eligible|no_native/.test(value) ? <StatusBadge state="passed" label={value} /> : <span>{String(value)}</span>]
    })} />
  )
}

export default function Builds({ api, appId, app }: PageContext) {
  const builds = useResource(appId ? () => getJson<Build[]>(api, `/applications/${appId}/builds`) : null, [api, appId], 5000)
  const environment = useResource(() => getJson<Environment>(api, '/build-environment'), [api])
  const profiles = useResource(appId ? () => getJson<Profile[]>(api, `/applications/${appId}/signing-profiles`) : null, [api, appId])
  const [selected, setSelected] = useState<string | null>(null)
  const [form, setForm] = useState({ commit_sha: '', module_path: ':app', variant: 'release', artifact_type: 'aab', sign_release: true, signing_profile_id: '' })
  const [message, setMessage] = useState('')
  if (!appId) return <><PageHeader title="Builds" /><NoApplication /></>
  const build = builds.data?.find(item => item.id === selected) ?? builds.data?.[0] ?? null

  async function start(event: FormEvent) {
    event.preventDefault(); setMessage('')
    const body: Record<string, unknown> = { ...form }
    if (!form.commit_sha) delete body.commit_sha
    if (!form.sign_release || !form.signing_profile_id) { delete body.signing_profile_id; if (!form.signing_profile_id) body.sign_release = false }
    try { await sendJson(api, `/applications/${appId}/builds`, 'POST', body); setMessage('Build queued in the isolated build worker.'); await builds.reload() }
    catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Build could not start') }
  }
  async function cancel(id: string) {
    try { await sendJson(api, `/applications/${appId}/builds/${id}/cancel`, 'POST'); await builds.reload() }
    catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Cancel failed') }
  }
  async function download(job: Build, artifact: Artifact) {
    try { await downloadBlob(api, `/applications/${appId}/builds/${job.id}/artifacts/${artifact.id}`, `${app?.name ?? 'app'}-${job.variant}.${artifact.type}`) }
    catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Download failed integrity verification') }
  }

  return (
    <>
      <PageHeader title="Builds" description="Isolated Android builds, independent validation and signing evidence." />
      <Notice tone="warning">Real Android build acceptance is <strong>unverified</strong>: no APK or AAB has yet been built through an approved toolchain in an acceptance run.</Notice>
      {app?.simulated && <Notice tone="simulated">Simulated applications cannot use the real build service. Their workflow artifacts are explicitly simulated and never publishable.</Notice>}
      <div className="grid-2">
        <Card title="Build environment">
          {environment.data ? (
            <KeyValues items={[
              ['Docker', <StatusBadge state={environment.data.docker_worker.docker_available ? 'configured' : 'not_configured'} label={environment.data.docker_worker.docker_available ? 'available' : 'unavailable'} />],
              ['Trusted worker image', <StatusBadge state={environment.data.docker_worker.image_configured ? 'configured' : 'not_configured'} />],
              ['Host JDK', environment.data.java.version ?? 'not detected'],
              ['Host Android SDK', environment.data.android_sdk.available ? environment.data.android_sdk.platform_versions.join(', ') || 'no platforms' : 'not detected'],
            ]} />
          ) : environment.error ? <ErrorState message={environment.error} /> : <Loading />}
          {environment.data?.compatibility.map(item => <Notice key={item} tone="warning">{item}</Notice>)}
        </Card>
        {!app?.simulated && (
          <Card title="Start a build">
            <form className="form-grid" onSubmit={start}>
              <label>Commit SHA (optional)<input value={form.commit_sha} placeholder="latest on default branch" onChange={event => setForm({ ...form, commit_sha: event.target.value.trim().toLowerCase() })} /></label>
              <label>Module<input value={form.module_path} onChange={event => setForm({ ...form, module_path: event.target.value })} /></label>
              <label>Variant<input value={form.variant} onChange={event => setForm({ ...form, variant: event.target.value })} /></label>
              <label>Artifact<select value={form.artifact_type} onChange={event => setForm({ ...form, artifact_type: event.target.value })}><option value="aab">AAB (release)</option><option value="apk">APK</option></select></label>
              <label>Signing profile<select value={form.signing_profile_id} onChange={event => setForm({ ...form, signing_profile_id: event.target.value, sign_release: Boolean(event.target.value) })}><option value="">Unsigned</option>{(profiles.data ?? []).map(item => <option key={item.id} value={item.id}>{item.name}{item.test_only ? ' (test only)' : item.production_approved ? '' : ' (needs production approval)'}</option>)}</select></label>
              <div className="form-actions"><button className="btn btn-primary"><Hammer size={14} aria-hidden /> Queue build</button></div>
            </form>
          </Card>
        )}
      </div>
      {!app?.simulated && (profiles.data ?? []).length > 0 && (
        <Card title="Signing profiles" label="Signing profiles">
          <table className="table">
            <thead><tr><th>Profile</th><th>Keystore</th><th>Certificate SHA-256</th><th>Expected upload certificate</th><th>Production</th></tr></thead>
            <tbody>{(profiles.data ?? []).map(item => {
              const matches = Boolean(item.certificate_sha256) && item.certificate_sha256 === item.expected_upload_certificate_sha256
              return (
                <tr key={item.id}>
                  <td>{item.name}{item.test_only && <span className="badge tone-warning">test only</span>}</td>
                  <td>{item.keystore_configured ? 'configured' : 'missing'}</td>
                  <td><Sha value={item.certificate_sha256} length={20} /></td>
                  <td><Sha value={item.expected_upload_certificate_sha256} length={20} />{item.certificate_sha256 && !matches && <span className="badge tone-danger">mismatch</span>}</td>
                  <td>{item.production_approved ? <StatusBadge state="approved" /> : (
                    <button type="button" className="btn" disabled={item.test_only || !item.keystore_configured || !matches}
                      onClick={() => { if (window.confirm(`Approve production signing for "${item.name}" against certificate ${item.certificate_sha256?.slice(0, 16)}…? This is an internal approval and does not upload anything to Google Play.`)) void sendJson(api, `/applications/${appId}/signing-profiles/${item.id}/approve-production`, 'POST', { approved: true }).then(() => profiles.reload()).catch(failure => setMessage(String(failure))) }}>
                      Approve production signing</button>
                  )}</td>
                </tr>
              )
            })}</tbody>
          </table>
          <p className="muted small">Signing passwords are referenced by backend environment variable names only; key material and paths are never sent to the browser.</p>
        </Card>
      )}
      {message && <Notice>{message}</Notice>}
      {builds.error && <ErrorState message={builds.error} onRetry={() => void builds.reload()} />}
      {builds.loading && !builds.data && <Loading label="Loading builds" />}
      {builds.data?.length === 0 && <EmptyState title="No builds yet">Queue a build above or run Prepare Release.</EmptyState>}
      {builds.data && builds.data.length > 0 && (
        <div className="split">
          <Card title="Build queue and history" className="run-list">
            <ul className="select-list">
              {builds.data.map(item => (
                <li key={item.id}>
                  <button type="button" className={item.id === build?.id ? 'selected' : ''} onClick={() => setSelected(item.id)} aria-pressed={item.id === build?.id}>
                    <span className="row"><strong>{item.variant} {item.artifact_type.toUpperCase()}</strong><StatusBadge state={item.status} /></span>
                    <span className="row"><Sha value={item.commit_sha} /><span className="muted small">{item.artifacts.length} artifact(s)</span></span>
                  </button>
                </li>
              ))}
            </ul>
          </Card>
          {build && (
            <div className="stack">
              <Card title={`${build.variant} ${build.artifact_type.toUpperCase()} build`} actions={<StatusBadge state={build.status} />} label="Build detail">
                <KeyValues items={[
                  ['Exact commit', <Sha value={build.commit_sha} length={40} />], ['Branch', build.branch], ['Module', build.module_path],
                  ['Signed release', build.sign_release ? 'yes' : 'no'], ['Progress', build.progress],
                  ['Worker heartbeat', formatTime(build.heartbeat_at)],
                  ['Error', build.error ? `${build.error_category ?? 'error'}: ${build.error}` : null],
                ]} />
                {['queued', 'running'].includes(build.status) && <button type="button" className="btn" onClick={() => void cancel(build.id)}><Square size={13} aria-hidden /> Cancel build</button>}
              </Card>
              {build.artifacts.map(artifact => (
                <Card key={artifact.id} title={`${artifact.type.toUpperCase()} artifact`} label="Artifact" actions={<button type="button" className="btn" onClick={() => void download(build, artifact)}><Download size={13} aria-hidden /> Download</button>}>
                  <KeyValues items={[['SHA-256', <Sha value={artifact.sha256} length={64} />], ['Size', `${(artifact.size_bytes / 1048576).toFixed(2)} MB`], ['Signed', artifact.signed ? 'yes' : 'no']]} />
                  <h3>Independent validator results</h3>
                  <ArtifactValidation artifact={artifact} />
                </Card>
              ))}
              <Card title="Sanitized build log">
                {build.log ? <pre className="log">{build.log}</pre> : <p className="muted">No log output yet.</p>}
              </Card>
            </div>
          )}
        </div>
      )}
    </>
  )
}
