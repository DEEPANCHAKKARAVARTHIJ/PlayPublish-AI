import { useEffect, useState } from 'react'
import { Activity, AlertCircle, AppWindow, ArrowUpRight, Boxes, Code2, Plus, ShieldCheck } from 'lucide-react'

type AppItem = { id: string; name: string; repository_url: string; package_name: string | null; version_name: string | null }
type Finding = { category: string; detected_value: string; source_file: string; source_line: number | null; evidence: string; confidence: string; verification_status: string; recommended_action: string }
type Report = { project_type: string; summary: Record<string, { value: string | number | null; verification_status: string; source_file: string; source_line: number | null; evidence: string }>; findings: Finding[]; dependencies: { coordinate: string; category: string; source_file: string; evidence: string }[]; permissions: { permission: string; source_file: string }[]; compliance: Finding[] }
type Analysis = { id: string; status: string; progress: string; branch: string; commit_sha: string; error: string | null; report: Report | null }
const API = import.meta.env.VITE_API_URL ?? 'http://localhost:8000/api/v1'

export default function Dashboard() {
  const [apps, setApps] = useState<AppItem[]>([])
  const [token, setToken] = useState(() => sessionStorage.getItem('playpublish-session'))
  const [username, setUsername] = useState('developer')
  const [password, setPassword] = useState('')
  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [notice, setNotice] = useState('')
  const [loading, setLoading] = useState(false)
  const [selected, setSelected] = useState<AppItem | null>(null)
  const [branches, setBranches] = useState<{ name: string; commit_sha: string }[]>([])
  const [branch, setBranch] = useState('')
  const [repositoryStatus, setRepositoryStatus] = useState('')
  const [analysis, setAnalysis] = useState<Analysis | null>(null)
  const [history, setHistory] = useState<Analysis[]>([])
  const [metrics, setMetrics] = useState({ applications: 0, analysis_queued: 0, analysis_running: 0, analysis_completed: 0, analysis_failed: 0 })
  const [selectedCommit, setSelectedCommit] = useState('')
  const [commits, setCommits] = useState<{ commit_sha: string; message: string; date: string }[]>([])
  const api = (path: string, init: RequestInit = {}) => fetch(`${API}${path}`, { ...init, headers: { ...init.headers, Authorization: `Bearer ${token}` } })
  async function refresh() {
    try { const [res, metricResponse] = await Promise.all([api('/applications'), api('/dashboard/metrics')]); if (res.status === 401) { sessionStorage.removeItem('playpublish-session'); setToken(null) } else if (res.ok) setApps(await res.json()); if (metricResponse.ok) setMetrics(await metricResponse.json()) }
    catch { setNotice('API is offline. Start the backend to connect your workspace.') }
  }
  useEffect(() => { if (token) void refresh() }, [token])
  async function login(event: React.FormEvent) {
    event.preventDefault(); setLoading(true); setNotice('')
    try {
      const res = await fetch(`${API}/auth/login`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username, password }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Sign in failed')
      const result = await res.json(); sessionStorage.setItem('playpublish-session', result.access_token); setPassword(''); setToken(result.access_token)
    } catch (error) { setNotice(error instanceof Error ? error.message : 'Sign in failed') } finally { setLoading(false) }
  }
  async function addApplication(event: React.FormEvent) {
    event.preventDefault(); setLoading(true); setNotice('')
    try {
      const res = await api('/applications', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, repository_url: url }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Could not add application')
      setName(''); setUrl(''); setShowForm(false); setNotice('Application added. Open it to connect the repository and analyze the selected branch.'); await refresh()
    } catch (error) { setNotice(error instanceof Error ? error.message : 'Request failed') } finally { setLoading(false) }
  }
  async function openWorkspace(app: AppItem) {
    setSelected(app); setNotice(''); setAnalysis(null); setHistory([]); setBranches([]); setRepositoryStatus('Validating repository access…')
    try {
      const connected = await api(`/applications/${app.id}/repository/validate`, { method: 'POST' })
      if (!connected.ok) throw new Error((await connected.json()).detail ?? 'Repository connection failed')
      const metadata = await connected.json(); setRepositoryStatus(`${metadata.visibility} · ${metadata.default_branch} · ${metadata.repository_size_kb} KB`); setBranch(metadata.default_branch)
      const [branchResponse, historyResponse] = await Promise.all([api(`/applications/${app.id}/repository/branches`), api(`/applications/${app.id}/analysis`)] )
      if (branchResponse.ok) { const items = await branchResponse.json(); setBranches(items); await loadCommits(app.id, metadata.default_branch) }
      if (historyResponse.ok) { const rows: Analysis[] = await historyResponse.json(); setHistory(rows); if (rows.length) setAnalysis(rows[0]) }
    } catch (error) { setRepositoryStatus('Connection failed'); setNotice(error instanceof Error ? error.message : 'Repository connection failed') }
  }
  async function loadCommits(applicationId: string, selectedBranch: string) {
    setCommits([]); setSelectedCommit('')
    const res = await api(`/applications/${applicationId}/repository/commits?branch=${encodeURIComponent(selectedBranch)}`)
    if (res.ok) { const data = await res.json(); const items = data.commits ?? []; setCommits(items); setSelectedCommit(items[0]?.commit_sha ?? '') }
  }
  async function startAnalysis() {
    if (!selected) return
    setNotice('')
    try {
      const res = await api(`/applications/${selected.id}/analysis`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ branch, commit_sha: selectedCommit || undefined }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Could not queue analysis')
      const job: Analysis = await res.json(); setAnalysis(job); setHistory(items => [job, ...items.filter(item => item.id !== job.id)])
    } catch (error) { setNotice(error instanceof Error ? error.message : 'Analysis request failed') }
  }
  useEffect(() => {
    if (!selected || !token || !analysis || !['queued', 'running'].includes(analysis.status)) return
    const timer = window.setInterval(async () => {
      const res = await api(`/applications/${selected.id}/analysis/${analysis.id}`)
      if (res.ok) { const next: Analysis = await res.json(); setAnalysis(next); setHistory(items => items.map(item => item.id === next.id ? next : item)) }
    }, 1800)
    return () => window.clearInterval(timer)
  }, [selected, token, analysis?.id, analysis?.status])
  if (!token) return <div className="login-shell"><form className="login-card" onSubmit={login}><div className="brand-mark"><Boxes size={21}/></div><div className="eyebrow">LOCAL WORKSPACE</div><h1>Sign in to PlayPublish</h1><p>Use the local account configured in your <code>.env</code> file.</p>{notice && <div className="notice"><AlertCircle size={16}/>{notice}</div>}<label>Username<input autoComplete="username" required value={username} onChange={e => setUsername(e.target.value)}/></label><label>Password<input autoComplete="current-password" required type="password" value={password} onChange={e => setPassword(e.target.value)}/></label><button className="primary-button modal-submit" disabled={loading}>{loading ? 'Signing in…' : 'Sign in'}</button></form></div>
  return <div className="shell"><aside className="sidebar"><a className="brand" href="#"><span className="brand-mark"><Boxes size={20}/></span><span>playpublish<span className="brand-ai">.ai</span><small>ANDROID RELEASE STUDIO</small></span></a><div className="workspace-select"><div className="workspace-avatar">P</div><span>Personal workspace<small>Local environment</small></span></div><div className="nav-group"><div className="nav-label">WORKSPACE</div><button className="nav-item active"><AppWindow size={17}/><span>My Applications</span></button></div><div className="sidebar-bottom"><button className="nav-item" onClick={() => { sessionStorage.removeItem('playpublish-session'); setToken(null) }}>Sign out</button></div></aside>
    <main className="main"><header className="topbar"><div className="breadcrumbs">Workspace <span>/</span> <strong>{selected?.name ?? 'My Applications'}</strong></div></header><div className="page-content"><div className="welcome-row"><div><div className="eyebrow"><span className="pulse"/> LOCAL WORKSPACE · PHASE 2</div><h1>{selected ? selected.name : 'Your Android projects'}</h1><p className="intro">{selected ? selected.repository_url : 'Connect a GitHub repository and inspect Android configuration without executing repository code.'}</p></div>{selected ? <button className="filter-button" onClick={() => setSelected(null)}>Back to applications</button> : <button className="primary-button" onClick={() => setShowForm(true)}><Plus size={17}/> Add application</button>}</div>
      {notice && <div className="notice"><AlertCircle size={16}/>{notice}<button onClick={() => setNotice('')}>×</button></div>}
      {!selected && <><div className="metrics"><Metric title="Applications" count={String(metrics.applications)} detail="Connected workspaces"/><Metric title="Analysis queued" count={String(metrics.analysis_queued)} detail="Waiting for worker"/><Metric title="Analysis running" count={String(metrics.analysis_running)} detail="Live backend jobs"/><Metric title="Analysis completed" count={String(metrics.analysis_completed)} detail={`${metrics.analysis_failed} failed`}/></div><section className="apps-section"><div className="section-heading"><div><h3>Your applications <span className="count-pill">{apps.length}</span></h3><p>Open an application to connect and analyze its repository.</p></div></div>{apps.length ? <div className="app-list">{apps.map(app => <div className="app-row" key={app.id}><div className="app-icon"><AppWindow size={20}/></div><div className="app-info"><strong>{app.name}</strong><span>{app.package_name ?? app.repository_url}</span></div><span className="status-badge"><i/> Registered</span><button className="row-action" onClick={() => void openWorkspace(app)}>Open <ArrowUpRight size={14}/></button></div>)}</div> : <div className="empty-state"><strong>No applications yet</strong><p>Add a GitHub repository to create your first workspace.</p></div>}</section></>}
      {selected && <section className="apps-section"><div className="section-heading"><div><h3>Repository connection</h3><p>{repositoryStatus}</p></div><span>{branches.length} branches</span></div><div className="app-row"><label>Branch <select value={branch} onChange={e => { const next = e.target.value; setBranch(next); if (selected) void loadCommits(selected.id, next) }}>{branches.map(item => <option key={item.name} value={item.name}>{item.name}</option>)}</select></label><label>Commit <select value={selectedCommit} onChange={e => setSelectedCommit(e.target.value)}>{commits.map(item => <option key={item.commit_sha} value={item.commit_sha}>{item.commit_sha.slice(0,12)} ? {item.message}</option>)}</select></label><button className="primary-button" disabled={!branches.length || ['queued','running'].includes(analysis?.status ?? '')} onClick={() => void startAnalysis()}><Code2 size={15}/> Analyze project</button></div>{analysis && <><div className="notice"><Activity size={16}/> {analysis.status.toUpperCase()} · {analysis.progress} · exact commit {analysis.commit_sha}{analysis.error ? ` · ${analysis.error}` : ''}</div>{analysis.report && <><h3>Android project information <small>{analysis.report.project_type} · static inspection; source was not executed</small></h3><div className="metrics">{Object.entries(analysis.report.summary).map(([key,value]) => <Metric key={key} title={key.replaceAll('_',' ')} count={value.value == null ? 'Unknown' : String(value.value)} detail={`${value.verification_status} · ${value.source_file}`} />)}</div><h3>Permissions</h3><ul>{analysis.report.permissions.map((item,index)=><li key={`${item.permission}-${index}`}>{item.permission} <small>{item.source_file}</small></li>)}</ul><h3>Dependencies</h3><ul>{analysis.report.dependencies.map((item,index)=><li key={`${item.coordinate}-${index}`}>{item.coordinate} · {item.category} <small>{item.source_file}</small></li>)}</ul><h3>Compliance findings</h3>{analysis.report.compliance.map((item,index)=><div className="notice" key={`${item.category}-${index}`}><ShieldCheck size={16}/><span>{item.category}: {item.detected_value} · {item.verification_status}<br/><small>{item.source_file}: {item.evidence}</small></span></div>)}</>}</>}{history.length > 0 && <><h3>Analysis history</h3>{history.map(item => <button className="row-action" key={item.id} onClick={() => setAnalysis(item)}>{item.branch} · {item.commit_sha.slice(0,12)} · {item.status}</button>)}</>}</section>}
      <footer>PlayPublish AI <span>•</span> Local-first Android analysis workspace</footer></div></main>
    {showForm && <div className="modal-backdrop" onMouseDown={e => e.target === e.currentTarget && setShowForm(false)}><form className="modal" onSubmit={addApplication}><button type="button" className="modal-close" onClick={() => setShowForm(false)}>×</button><div className="modal-icon"><Plus size={20}/></div><div className="eyebrow">NEW WORKSPACE</div><h2>Add an application</h2><p>Connect a public repository or a private repository accessible to the backend GitHub token.</p><label>Application name<input required maxLength={120} value={name} onChange={e => setName(e.target.value)} placeholder="e.g. Starfall Runner"/></label><label>GitHub repository URL<input required type="url" value={url} onChange={e => setUrl(e.target.value)} placeholder="https://github.com/you/your-game"/></label><div className="modal-note"><ShieldCheck size={15}/> GitHub tokens stay on the backend and are never sent to this page.</div><button className="primary-button modal-submit" disabled={loading}>{loading ? 'Adding…' : 'Create workspace'} <ArrowUpRight size={15}/></button></form></div>}
  </div>
}

function Metric({ title, count, detail }: { title: string; count: string; detail: string }) { return <div className="metric-card"><div className="metric-icon green"><Code2 size={17}/></div><span className="metric-title">{title}</span><strong>{count}</strong><small>{detail}</small></div> }
