import { useEffect, useState } from 'react'
import { Activity, AlertCircle, AppWindow, ArrowUpRight, Bot, Boxes, Check, ChevronDown, CircleHelp, CloudUpload, Code2, FileCheck2, Gauge, LayoutDashboard, Plus, Search, Settings2, ShieldCheck, Sparkles, WandSparkles } from 'lucide-react'

type AppItem = { id: string; name: string; repository_url: string; package_name: string | null; version_name: string | null }
const API = import.meta.env.VITE_API_URL ?? 'http://localhost:8000/api/v1'
const navigation = [
  { section: 'WORKSPACE', items: [[LayoutDashboard, 'Overview'], [AppWindow, 'My Applications'], [Activity, 'Agent Activity']] },
  { section: 'PREPARE', items: [[Boxes, 'Build Management'], [Sparkles, 'Store Listings'], [WandSparkles, 'Creative Assets'], [ShieldCheck, 'Compliance Center'], [FileCheck2, 'Testing Management']] },
  { section: 'RELEASE', items: [[CloudUpload, 'Release Management'], [Check, 'Approval Center']] },
] as const

export default function Dashboard() {
  const [apps, setApps] = useState<AppItem[]>([])
  const [showForm, setShowForm] = useState(false)
  const [name, setName] = useState('')
  const [url, setUrl] = useState('')
  const [notice, setNotice] = useState('')
  const [loading, setLoading] = useState(false)
  const [token, setToken] = useState(() => sessionStorage.getItem('playpublish-session'))
  const [username, setUsername] = useState('developer')
  const [password, setPassword] = useState('')
  const api = (path: string, init: RequestInit = {}) => fetch(`${API}${path}`, {
    ...init,
    headers: { ...init.headers, Authorization: `Bearer ${token}` },
  })
  async function refresh() {
    try {
      const res = await api('/applications')
      if (res.status === 401) { sessionStorage.removeItem('playpublish-session'); setToken(null); return }
      if (res.ok) setApps(await res.json())
    }
    catch { setNotice('API is offline. Start the backend to connect your workspace.') }
  }
  useEffect(() => { if (token) void refresh() }, [token])
  async function login(event: React.FormEvent) {
    event.preventDefault(); setLoading(true); setNotice('')
    try {
      const res = await fetch(`${API}/auth/login`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username, password }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Sign in failed')
      const result = await res.json()
      sessionStorage.setItem('playpublish-session', result.access_token)
      setPassword(''); setToken(result.access_token)
    } catch (error) { setNotice(error instanceof Error ? error.message : 'Sign in failed') }
    finally { setLoading(false) }
  }
  async function addApplication(event: React.FormEvent) {
    event.preventDefault(); setLoading(true); setNotice('')
    try {
      const res = await api('/applications', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, repository_url: url }) })
      if (!res.ok) throw new Error((await res.json()).detail ?? 'Could not add application')
      setName(''); setUrl(''); setShowForm(false); setNotice('Application added. Repository analysis is not included in Phase 1.'); await refresh()
    } catch (error) { setNotice(error instanceof Error ? error.message : 'Request failed') }
    finally { setLoading(false) }
  }
  if (!token) return <div className="login-shell"><form className="login-card" onSubmit={login}><div className="brand-mark"><Boxes size={21}/></div><div className="eyebrow">LOCAL WORKSPACE</div><h1>Sign in to PlayPublish</h1><p>Use the local account configured in your <code>.env</code> file.</p>{notice && <div className="notice"><AlertCircle size={16}/>{notice}</div>}<label>Username<input autoComplete="username" required value={username} onChange={e => setUsername(e.target.value)}/></label><label>Password<input autoComplete="current-password" required type="password" value={password} onChange={e => setPassword(e.target.value)}/></label><button className="primary-button modal-submit" disabled={loading}>{loading ? 'Signing in…' : 'Sign in'}</button></form></div>
  return <div className="shell">
    <aside className="sidebar">
      <a className="brand" href="#"><span className="brand-mark"><Boxes size={20}/></span><span>playpublish<span className="brand-ai">.ai</span><small>ANDROID RELEASE STUDIO</small></span></a>
      <div className="workspace-select"><div className="workspace-avatar">P</div><span>Personal workspace<small>Local environment</small></span><ChevronDown size={15}/></div>
      {navigation.map(group => <div className="nav-group" key={group.section}><div className="nav-label">{group.section}</div>{group.items.map(([Icon, label]) => <button className={`nav-item ${label === 'Overview' ? 'active' : ''}`} key={label}><Icon size={17}/><span>{label}</span>{label === 'Approval Center' && <b className="nav-count">0</b>}</button>)}</div>)}
      <div className="sidebar-bottom"><button className="nav-item"><Gauge size={17}/><span>API Usage & Costs</span></button><button className="nav-item"><Settings2 size={17}/><span>Settings</span></button><div className="profile"><div className="profile-avatar">JD</div><span>Developer<small>Local account</small></span><ChevronDown size={15}/></div></div>
    </aside>
    <main className="main"><header className="topbar"><div className="breadcrumbs">Workspace <span>/</span> <strong>Overview</strong></div><div className="top-actions"><button className="icon-button"><CircleHelp size={17}/></button><button className="avatar-small" title="Sign out" onClick={() => { sessionStorage.removeItem('playpublish-session'); setToken(null) }}>JD</button></div></header>
      <div className="page-content"><div className="welcome-row"><div><div className="eyebrow"><span className="pulse"/> LOCAL WORKSPACE <span className="dot-sep">·</span> PHASE 1</div><h1>Good morning, Developer <span className="wave">✳</span></h1><p className="intro">Your Android releases, in one place. Let’s get your next game ready.</p></div><button className="primary-button" onClick={() => setShowForm(true)}><Plus size={17}/> Add application</button></div>
      {notice && <div className="notice"><AlertCircle size={16}/>{notice}<button onClick={() => setNotice('')}>×</button></div>}
      <section className="hero"><div className="hero-text"><div className="hero-kicker"><Bot size={14}/> YOUR PUBLISHING COPILOT</div><h2>From code to<br/><em>ready for review.</em></h2><p>Add an Android repository to begin. PlayPublish will help you analyze, build, test, and prepare your store release.</p><button className="hero-button" onClick={() => setShowForm(true)}>Get started <ArrowUpRight size={15}/></button></div><div className="hero-graphic"><div className="orbit orbit-one"/><div className="orbit orbit-two"/><div className="graphic-core"><Boxes size={38}/></div><div className="float-card card-analyze"><Code2 size={14}/><span>Project analysis</span><i/></div><div className="float-card card-build"><AppWindow size={14}/><span>Build AAB</span><i/></div><div className="float-card card-release"><ShieldCheck size={14}/><span>Human review</span><i/></div><div className="spark spark-a">✳</div><div className="spark spark-b">✦</div></div><div className="hero-grid"/></section>
      <div className="section-heading"><div><h3>Release overview</h3><p>A quick look at your publishing pipeline</p></div><button className="period-select">All applications <ChevronDown size={14}/></button></div>
      <div className="metrics"><Metric title="Applications" count={String(apps.length).padStart(2,'0')} icon={<AppWindow size={17}/>} tone="green" detail="In your workspace"/><Metric title="In progress" count="00" icon={<Activity size={17}/>} tone="blue" detail="Active workflows"/><Metric title="Needs your review" count="00" icon={<FileCheck2 size={17}/>} tone="amber" detail="Pending approvals"/><Metric title="Ready to publish" count="00" icon={<CloudUpload size={17}/>} tone="purple" detail="All checks passed"/></div>
      <section className="apps-section"><div className="section-heading"><div><h3>Your applications <span className="count-pill">{apps.length}</span></h3><p>Manage games and apps from one workspace</p></div><div className="list-actions"><button className="search-button"><Search size={16}/><span>Search apps</span><kbd>⌘ K</kbd></button><button className="filter-button">Filter <ChevronDown size={14}/></button></div></div>
        {apps.length ? <div className="app-list">{apps.map(app => <div className="app-row" key={app.id}><div className="app-icon"><AppWindow size={20}/></div><div className="app-info"><strong>{app.name}</strong><span>{app.package_name ?? app.repository_url}</span></div><span className="status-badge"><i/> Added</span><span className="version">{app.version_name ? `v${app.version_name}` : '—'}</span><button className="row-action">Open <ArrowUpRight size={14}/></button></div>)}</div> : <div className="empty-state"><div className="empty-icon"><AppWindow size={21}/></div><strong>No applications yet</strong><p>Add a repository to create your first publishing workspace.</p><button className="outline-button" onClick={() => setShowForm(true)}><Plus size={15}/> Add your first app</button></div>}
      </section>
      <footer>PlayPublish AI <span>•</span> Local-first publishing workspace <span className="footer-right">Need a hand? <a href="#">View quickstart <ArrowUpRight size={12}/></a></span></footer></div>
    </main>
    {showForm && <div className="modal-backdrop" onMouseDown={e => e.target === e.currentTarget && setShowForm(false)}><form className="modal" onSubmit={addApplication}><button type="button" className="modal-close" onClick={() => setShowForm(false)}>×</button><div className="modal-icon"><Plus size={20}/></div><div className="eyebrow">NEW WORKSPACE</div><h2>Add an application</h2><p>Connect a public or private GitHub repository to start preparing your Android release.</p><label>Application name<input required maxLength={120} value={name} onChange={e => setName(e.target.value)} placeholder="e.g. Starfall Runner"/></label><label>GitHub repository URL<input required type="url" value={url} onChange={e => setUrl(e.target.value)} placeholder="https://github.com/you/your-game"/></label><div className="modal-note"><ShieldCheck size={15}/> Repository access and analysis are not yet enabled. No code is cloned in Phase 1.</div><button className="primary-button modal-submit" disabled={loading}>{loading ? 'Adding…' : 'Create workspace'} <ArrowUpRight size={15}/></button></form></div>}
  </div>
}
function Metric({title,count,icon,tone,detail}:{title:string;count:string;icon:React.ReactNode;tone:string;detail:string}) { return <div className="metric-card"><div className={`metric-icon ${tone}`}>{icon}</div><span className="metric-title">{title}</span><strong>{count}</strong><small>{detail}</small></div> }
