import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { AppWindow, Code2, Plus } from 'lucide-react'
import { getJson, sendJson, useResource } from '../app/api'
import type { Api } from '../app/api'
import type { PageContext } from '../app/App'
import { href, navigate } from '../app/router'
import type { AppSummary } from '../app/types'
import { Card, EmptyState, ErrorState, KeyValues, Loading, ModeBadge, Notice, PageHeader, Sha, StatusBadge, formatTime } from '../app/ui'

type Analysis = { id: string; status: string; progress: string; branch: string; commit_sha: string; error: string | null; report: { summary: Record<string, { value: string | number | null; verification_status: string }>; permissions: { permission: string }[]; dependencies: { coordinate: string; category: string }[] } | null }

export function AppIcon({ api, app, size = 44 }: { api: Api; app: AppSummary; size?: number }) {
  const [url, setUrl] = useState<string | null>(null)
  useEffect(() => {
    if (!app.icon_asset_id) { setUrl(null); return }
    let revoked = false
    let objectUrl: string | null = null
    void (async () => {
      const response = await api(`/applications/${app.id}/assets/${app.icon_asset_id}/download`)
      if (!response.ok || revoked) return
      objectUrl = URL.createObjectURL(await response.blob())
      setUrl(objectUrl)
    })()
    return () => { revoked = true; if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [api, app.id, app.icon_asset_id])
  return url
    ? <img className="app-icon" src={url} width={size} height={size} alt={`${app.name} approved icon`} />
    : <span className="app-icon placeholder" style={{ width: size, height: size }} aria-hidden><AppWindow size={size / 2} /></span>
}

export default function Applications(props: PageContext) {
  return props.route.id ? <ApplicationDetail {...props} id={props.route.id} /> : <ApplicationList {...props} />
}

function ApplicationList({ api, apps, reloadApps }: PageContext) {
  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [simulated, setSimulated] = useState(false)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function add(event: FormEvent) {
    event.preventDefault()
    setBusy(true); setError('')
    try {
      const created = await sendJson<{ id: string }>(api, '/applications', 'POST', { name, repository_url: url, simulated })
      setName(''); setUrl(''); setSimulated(false); setShowForm(false)
      await reloadApps()
      navigate(href('applications', created.id, { app: created.id }))
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Could not add application')
    } finally { setBusy(false) }
  }
  return (
    <>
      <PageHeader title="Applications" description="Every application with its repository, source commit and release status." actions={<button type="button" className="btn btn-primary" onClick={() => setShowForm(!showForm)} aria-expanded={showForm}><Plus size={14} aria-hidden /> Add application</button>} />
      {showForm && (
        <Card title="Add application">
          <form className="form-grid" onSubmit={add}>
            <label>Name<input required value={name} onChange={event => setName(event.target.value)} /></label>
            <label>GitHub repository URL<input required placeholder="https://github.com/owner/repository" value={url} onChange={event => setUrl(event.target.value)} /></label>
            <label className="checkbox"><input type="checkbox" checked={simulated} onChange={event => setSimulated(event.target.checked)} /> Simulated application (deterministic fixture evidence only; can never publish)</label>
            {error && <p className="field-error" role="alert">{error}</p>}
            <div className="form-actions"><button className="btn btn-primary" disabled={busy}>{busy ? 'Adding…' : 'Add application'}</button></div>
          </form>
        </Card>
      )}
      {apps.length === 0 ? <EmptyState title="No applications yet">Add a GitHub repository, or a simulated application to explore the workflow safely.</EmptyState> : (
        <div className="app-grid">
          {apps.map(app => (
            <article key={app.id} className={app.simulated ? 'app-card card simulated' : 'app-card card'}>
              <header>
                <AppIcon api={api} app={app} />
                <div>
                  <h2><a href={href('applications', app.id, { app: app.id })}>{app.name}</a></h2>
                  <p className="muted">{app.package_name ?? 'Package not yet analyzed'}</p>
                </div>
                <ModeBadge simulated={app.simulated} />
              </header>
              <KeyValues items={[
                ['Repository', <span className="truncate" title={app.repository_url}>{app.repository_url.replace('https://github.com/', '')}</span>],
                ['Source commit', <Sha value={app.current_commit} />],
                ['Version', app.version_name ? `${app.version_name} (${app.version_code ?? '?'})` : '—'],
              ]} />
              <ul className="status-strip" aria-label={`${app.name} status`}>
                <li><span>Analysis</span><StatusBadge state={app.analysis.status} /></li>
                <li><span>Build</span><StatusBadge state={app.build.status} /></li>
                <li><span>Listing</span><StatusBadge state={app.listing.status} /></li>
                <li><span>Assets</span><StatusBadge state={app.assets.approved ? 'approved' : app.assets.total ? 'pending' : 'not_started'} label={`${app.assets.approved}/${app.assets.total} approved`} /></li>
                <li><span>Compliance</span><StatusBadge state={app.compliance.status} /></li>
                <li><span>Release</span><StatusBadge state={app.release_readiness} /></li>
              </ul>
            </article>
          ))}
        </div>
      )}
    </>
  )
}

function ApplicationDetail({ api, id, reloadApps }: PageContext & { id: string }) {
  const summary = useResource(() => getJson<AppSummary>(api, `/applications/${id}/summary`), [api, id])
  const history = useResource(() => getJson<Analysis[]>(api, `/applications/${id}/analysis`), [api, id], 5000)
  const [branches, setBranches] = useState<{ name: string; commit_sha: string }[]>([])
  const [branch, setBranch] = useState('')
  const [commits, setCommits] = useState<{ commit_sha: string; message: string }[]>([])
  const [commit, setCommit] = useState('')
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const app = summary.data

  async function loadCommits(name: string) {
    const response = await api(`/applications/${id}/repository/commits?branch=${encodeURIComponent(name)}`)
    if (response.ok) { const rows = await response.json(); setCommits(rows); setCommit(rows[0]?.commit_sha ?? '') }
  }
  async function validate() {
    setBusy(true); setMessage('Validating repository access…')
    try {
      await sendJson(api, `/applications/${id}/repository/validate`, 'POST')
      const rows = await getJson<{ name: string; commit_sha: string }[]>(api, `/applications/${id}/repository/branches`)
      setBranches(rows); setBranch(rows[0]?.name ?? '')
      if (rows[0]) await loadCommits(rows[0].name)
      setMessage('Repository validated through the backend. No token is ever sent to the browser.')
      await summary.reload(); await reloadApps()
    } catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Validation failed') } finally { setBusy(false) }
  }
  async function analyze() {
    setBusy(true)
    try {
      await sendJson(api, `/applications/${id}/analysis`, 'POST', { branch: branch || undefined, commit_sha: commit || undefined })
      setMessage('Analysis queued in the persistent analysis worker.')
      await history.reload()
    } catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Analysis could not start') } finally { setBusy(false) }
  }
  const latest = history.data?.[0]
  if (summary.error) return <ErrorState message={summary.error} onRetry={() => void summary.reload()} />
  if (!app) return <Loading label="Loading application" />
  return (
    <>
      <PageHeader title={app.name} description={app.repository_url} actions={<><ModeBadge simulated={app.simulated} /><a className="btn btn-primary" href={href('prepare', undefined, { app: id })}>Prepare Release</a></>} />
      {app.simulated && <Notice tone="simulated">Simulated application: only deterministic fixture evidence. Real repository, build and publishing services are disabled for it, and nothing it produces can be published.</Notice>}
      <div className="grid-2">
        <Card title="Release status">
          <KeyValues items={[
            ['Package', app.package_name], ['Source commit', <Sha value={app.current_commit} length={40} />],
            ['Version', app.version_name ? `${app.version_name} (code ${app.version_code})` : null],
            ['Analysis', <StatusBadge state={app.analysis.status} />], ['Build', <StatusBadge state={app.build.status} />],
            ['Listing', <StatusBadge state={app.listing.status} />], ['Creative assets', `${app.assets.approved} of ${app.assets.total} approved`],
            ['Compliance', <StatusBadge state={app.compliance.status} />], ['Publishing connection', <StatusBadge state={app.publishing.connection} />],
            ['Release readiness', <StatusBadge state={app.release_readiness} />],
          ]} />
          <nav className="quick-links" aria-label="Application workspaces">
            {(['workflows', 'builds', 'listings', 'assets', 'compliance', 'publishing'] as const).map(section => <a key={section} className="btn btn-ghost" href={href(section, undefined, { app: id })}>{section}</a>)}
          </nav>
        </Card>
        <Card title="Repository and analysis">
          {app.simulated ? <p className="muted">Simulated applications are analyzed from the built-in fixture by Prepare Release.</p> : (
            <>
              <div className="form-actions"><button type="button" className="btn" disabled={busy} onClick={() => void validate()}>Validate repository</button></div>
              {branches.length > 0 && (
                <div className="form-grid">
                  <label>Branch<select value={branch} onChange={event => { setBranch(event.target.value); void loadCommits(event.target.value) }}>{branches.map(item => <option key={item.name}>{item.name}</option>)}</select></label>
                  <label>Commit<select value={commit} onChange={event => setCommit(event.target.value)}>{commits.map(item => <option key={item.commit_sha} value={item.commit_sha}>{item.commit_sha.slice(0, 12)} · {item.message}</option>)}</select></label>
                  <div className="form-actions"><button type="button" className="btn btn-primary" disabled={busy || !commit} onClick={() => void analyze()}><Code2 size={14} aria-hidden /> Analyze commit</button></div>
                </div>
              )}
            </>
          )}
          {message && <Notice>{message}</Notice>}
          {latest && (
            <>
              <h3>Latest analysis</h3>
              <KeyValues items={[['Status', <StatusBadge state={latest.status} />], ['Commit', <Sha value={latest.commit_sha} />], ['Progress', latest.progress], ['Error', latest.error]]} />
              {latest.report && (
                <KeyValues items={Object.entries(latest.report.summary).slice(0, 8).map(([key, value]) => [key.replace(/_/g, ' '), `${value.value ?? 'unknown'} (${value.verification_status})`])} />
              )}
            </>
          )}
        </Card>
      </div>
      <Card title="Analysis history">
        {history.loading && !history.data ? <Loading /> : history.data?.length ? (
          <table className="table">
            <thead><tr><th>Status</th><th>Branch</th><th>Commit</th><th>Progress</th></tr></thead>
            <tbody>{history.data.map(item => <tr key={item.id}><td><StatusBadge state={item.status} /></td><td>{item.branch}</td><td><Sha value={item.commit_sha} /></td><td>{item.progress}</td></tr>)}</tbody>
          </table>
        ) : <p className="muted">No analysis yet. {app.simulated ? '' : 'Validate the repository, then analyze a commit.'}</p>}
      </Card>
      <p className="muted small">Created {formatTime(app.created_at)}.</p>
    </>
  )
}
