import { useCallback, useEffect, useMemo, useState } from 'react'
import type { FormEvent } from 'react'
import {
  Activity, AppWindow, Boxes, CheckSquare, FileCheck2, GitBranch, Hammer, Image, LayoutDashboard,
  LogOut, Menu, MonitorSmartphone, Rocket, Settings as SettingsIcon, Store, X,
} from 'lucide-react'
import { API_BASE, errorMessage, getJson, makeApi, readSession } from './api'
import type { SessionInfo } from './api'
import type { Api } from './api'
import { SECTIONS, href, navigate, readStoredApplication, storeApplication, useRoute } from './router'
import type { SectionId } from './router'
import { useTheme } from './theme'
import type { ThemePreference } from './theme'
import type { AppSummary } from './types'
import { ModeBadge } from './ui'
import Overview from '../pages/Overview'
import Applications from '../pages/Applications'
import Workflows from '../pages/Workflows'
import PrepareRelease from '../pages/PrepareRelease'
import Builds from '../pages/Builds'
import Listings from '../pages/Listings'
import Assets from '../pages/Assets'
import Compliance from '../pages/Compliance'
import Publishing from '../pages/Publishing'
import PlayConsole from '../pages/PlayConsole'
import Approvals from '../pages/Approvals'
import ActivityPage from '../pages/Activity'
import Settings from '../pages/Settings'

const ICONS: Record<string, typeof Activity> = {
  overview: LayoutDashboard, applications: AppWindow, workflows: GitBranch, builds: Hammer, listings: Store,
  assets: Image, compliance: FileCheck2, publishing: Rocket, 'play-console': MonitorSmartphone,
  approvals: CheckSquare, activity: Activity, settings: SettingsIcon,
}

export default function App() {
  const [session, setSession] = useState<SessionInfo | null>(null)
  const [checking, setChecking] = useState(true)
  const [notice, setNotice] = useState('')
  useEffect(() => {
    let active = true
    void readSession().then(value => { if (active) { setSession(value); setChecking(false) } })
    return () => { active = false }
  }, [])
  const expire = useCallback(() => { setSession(null); setNotice('Your session ended. Sign in again.') }, [])
  const api = useMemo(() => (session ? makeApi(session.csrf_token, expire) : null), [session, expire])
  const signOut = useCallback(async (everywhere = false) => {
    if (api) {
      try { await api(everywhere ? '/auth/logout-all' : '/auth/logout', { method: 'POST' }) } catch { /* cookie expires anyway */ }
    }
    setSession(null)
    setNotice(everywhere ? 'Signed out of every session.' : '')
  }, [api])
  if (checking) return <main className="login"><p className="muted" role="status">Checking session…</p></main>
  if (!session || !api) return <Login notice={notice} onSignedIn={value => { setNotice(''); setSession(value) }} />
  return <Shell api={api} onSignOut={signOut} />
}

function Login({ onSignedIn, notice }: { onSignedIn: (session: SessionInfo) => void; notice: string }) {
  const [username, setUsername] = useState('developer')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  async function submit(event: FormEvent) {
    event.preventDefault()
    setBusy(true); setError('')
    try {
      const response = await fetch(`${API_BASE}/auth/login`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username, password }),
        credentials: 'include',
      })
      if (!response.ok) throw new Error(await errorMessage(response))
      const result = await response.json() as SessionInfo
      setPassword('')
      onSignedIn(result)
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Sign in failed')
    } finally {
      setBusy(false)
    }
  }
  return (
    <main className="login">
      <form className="login-card card" onSubmit={submit} aria-label="Sign in">
        <div className="brand"><span className="brand-mark"><Boxes size={18} aria-hidden /></span> PlayPublish AI</div>
        <h1>Sign in</h1>
        <p className="muted">Local publishing workspace. Credentials are checked by the backend only.</p>
        <label>Username<input autoComplete="username" value={username} onChange={event => setUsername(event.target.value)} /></label>
        <label>Password<input type="password" autoComplete="current-password" value={password} onChange={event => setPassword(event.target.value)} /></label>
        {notice && !error && <p className="muted" role="status">{notice}</p>}
        {error && <p className="field-error" role="alert">{error}</p>}
        <button className="btn btn-primary" disabled={busy || !password}>{busy ? 'Signing in…' : 'Sign in'}</button>
      </form>
    </main>
  )
}

function Shell({ api, onSignOut }: { api: Api; onSignOut: (everywhere?: boolean) => Promise<void> }) {
  const route = useRoute()
  const [theme, setTheme] = useTheme()
  const [apps, setApps] = useState<AppSummary[]>([])
  const [appsError, setAppsError] = useState('')
  const [menuOpen, setMenuOpen] = useState(false)
  const appId = route.query.get('app') ?? readStoredApplication()
  const selected = apps.find(item => item.id === appId) ?? null

  const loadApps = useCallback(async () => {
    try {
      setApps(await getJson<AppSummary[]>(api, '/applications/summaries'))
      setAppsError('')
    } catch (failure) {
      setAppsError(failure instanceof Error ? failure.message : 'Applications could not be loaded')
    }
  }, [api])
  useEffect(() => { void loadApps() }, [loadApps])
  useEffect(() => { if (appId) storeApplication(appId) }, [appId])
  useEffect(() => { setMenuOpen(false) }, [route.section, route.id])

  const selectApplication = (id: string) => {
    storeApplication(id || null)
    const query = Object.fromEntries(route.query.entries())
    navigate(href(route.section, route.section === 'applications' && id ? id : route.id, { ...query, app: id || undefined }))
  }
  const linkFor = (section: SectionId) => href(section, undefined, { app: selected?.id })
  const context = { api, appId: selected?.id ?? null, app: selected, apps, reloadApps: loadApps, route }

  return (
    <div className="shell">
      <a className="skip-link" href="#main">Skip to content</a>
      <aside className={menuOpen ? 'sidebar open' : 'sidebar'} aria-label="Primary">
        <div className="brand"><span className="brand-mark"><Boxes size={18} aria-hidden /></span> PlayPublish AI</div>
        <nav>
          <ul>
            {SECTIONS.map(item => {
              const Icon = ICONS[item.id]
              const active = route.section === item.id
              return (
                <li key={item.id}>
                  <a href={linkFor(item.id)} className={active ? 'nav-link active' : 'nav-link'} aria-current={active ? 'page' : undefined}>
                    <Icon size={16} aria-hidden /> {item.label}
                  </a>
                </li>
              )
            })}
          </ul>
        </nav>
        <button type="button" className="btn btn-ghost sign-out" onClick={() => { void onSignOut() }}><LogOut size={15} aria-hidden /> Sign out</button>
        <button type="button" className="btn btn-ghost sign-out-all" onClick={() => { void onSignOut(true) }}>Sign out everywhere</button>
      </aside>
      <div className="main-column">
        <header className="topbar">
          <button type="button" className="btn btn-ghost menu-toggle" aria-label={menuOpen ? 'Close navigation' : 'Open navigation'} aria-expanded={menuOpen} onClick={() => setMenuOpen(!menuOpen)}>
            {menuOpen ? <X size={18} /> : <Menu size={18} />}
          </button>
          <label className="app-picker">
            <span className="sr-only">Application</span>
            <select aria-label="Application" value={selected?.id ?? ''} onChange={event => selectApplication(event.target.value)}>
              <option value="">All applications</option>
              {apps.map(item => <option key={item.id} value={item.id}>{item.name}{item.simulated ? ' (simulated)' : ''}</option>)}
            </select>
          </label>
          {selected && <ModeBadge simulated={selected.simulated} />}
          <div className="topbar-actions">
            <a className="btn btn-primary" href={href('prepare', undefined, { app: selected?.id })}><Rocket size={14} aria-hidden /> Prepare Release</a>
            <label className="theme-picker">
              <span className="sr-only">Theme</span>
              <select aria-label="Theme" value={theme} onChange={event => setTheme(event.target.value as ThemePreference)}>
                <option value="system">System theme</option>
                <option value="light">Light theme</option>
                <option value="dark">Dark theme</option>
              </select>
            </label>
          </div>
        </header>
        <main id="main" className="content" tabIndex={-1}>
          {appsError && <div className="state-error" role="alert">{appsError}</div>}
          <Page context={context} />
        </main>
      </div>
    </div>
  )
}

export type PageContext = {
  api: Api
  appId: string | null
  app: AppSummary | null
  apps: AppSummary[]
  reloadApps: () => Promise<void>
  route: ReturnType<typeof useRoute>
}

function Page({ context }: { context: PageContext }) {
  switch (context.route.section) {
    case 'applications': return <Applications {...context} />
    case 'workflows': return <Workflows {...context} />
    case 'prepare': return <PrepareRelease {...context} />
    case 'builds': return <Builds {...context} />
    case 'listings': return <Listings {...context} />
    case 'assets': return <Assets {...context} />
    case 'compliance': return <Compliance {...context} />
    case 'publishing': return <Publishing {...context} />
    case 'play-console': return <PlayConsole {...context} />
    case 'approvals': return <Approvals {...context} />
    case 'activity': return <ActivityPage {...context} />
    case 'settings': return <Settings {...context} />
    default: return <Overview {...context} />
  }
}
