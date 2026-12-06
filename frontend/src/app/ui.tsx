import type { ReactNode } from 'react'
import { AlertTriangle, Inbox, Loader2, RefreshCw, ShieldAlert } from 'lucide-react'

export type Tone = 'success' | 'warning' | 'danger' | 'info' | 'neutral' | 'simulated'

const TONES: Record<string, Tone> = {
  completed: 'success', approved: 'success', passed: 'success', satisfied: 'success', verified: 'success',
  running: 'info', queued: 'info', waiting_external: 'info', in_preparation: 'info', prepared: 'info', tested: 'success',
  configured: 'info', independently_verified: 'success',
  waiting_approval: 'warning', waiting_developer_input: 'warning', pending: 'warning', blocked: 'warning', cancelling: 'warning',
  draft: 'warning', requires_developer_confirmation: 'warning', requires_evidence: 'warning', draft_prepared: 'warning',
  ready_for_submission_review: 'success', approved_internally: 'success', ready_for_release_review: 'success',
  manifest_prepared: 'success', simulation_complete: 'simulated',
  failed: 'danger', unknown: 'danger', unknown_external_outcome: 'danger', stale: 'danger', rejected: 'danger', error: 'danger',
  not_configured: 'neutral', not_started: 'neutral', skipped: 'neutral', cancelled: 'neutral', stopped: 'danger', superseded: 'neutral',
}

export function toneFor(state: string | null | undefined): Tone {
  return TONES[state ?? ''] ?? 'neutral'
}

export function humanize(state: string | null | undefined): string {
  return (state ?? 'unknown').replace(/_/g, ' ')
}

export function StatusBadge({ state, label }: { state: string | null | undefined; label?: string }) {
  return <span className={`badge tone-${toneFor(state)}`}>{label ?? humanize(state)}</span>
}

export function ModeBadge({ simulated, mode }: { simulated: boolean; mode?: string }) {
  return simulated
    ? <span className="badge tone-simulated" title="Deterministic fixture evidence; never publishable">Simulated</span>
    : <span className="badge tone-info" title="Real operations against real evidence">{mode ? `Actual · ${humanize(mode)}` : 'Actual'}</span>
}

export function PageHeader({ title, description, actions }: { title: string; description?: string; actions?: ReactNode }) {
  return (
    <header className="page-header">
      <div>
        <h1>{title}</h1>
        {description && <p>{description}</p>}
      </div>
      {actions && <div className="page-actions">{actions}</div>}
    </header>
  )
}

export function Card({ title, children, actions, className = '', label }: { title?: string; children: ReactNode; actions?: ReactNode; className?: string; label?: string }) {
  return (
    <section className={`card ${className}`} aria-label={label ?? title}>
      {(title || actions) && <div className="card-header">{title && <h2>{title}</h2>}{actions}</div>}
      {children}
    </section>
  )
}

export function Loading({ label = 'Loading' }: { label?: string }) {
  return <div className="state-loading" role="status"><Loader2 size={16} className="spin" aria-hidden /> {label}…</div>
}

export function EmptyState({ title, children, action }: { title: string; children?: ReactNode; action?: ReactNode }) {
  return (
    <div className="state-empty">
      <Inbox size={22} aria-hidden />
      <strong>{title}</strong>
      {children && <p>{children}</p>}
      {action}
    </div>
  )
}

export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="state-error" role="alert">
      <AlertTriangle size={16} aria-hidden />
      <span>{message}</span>
      {onRetry && <button type="button" className="btn btn-ghost" onClick={onRetry}><RefreshCw size={13} aria-hidden /> Retry</button>}
    </div>
  )
}

export function Notice({ tone = 'info', children }: { tone?: Tone; children: ReactNode }) {
  return <div className={`notice tone-${tone}`} role="status">{children}</div>
}

/** States plainly that an internal approval is not a Google Play decision or authorization. */
export function BoundaryNote({ children }: { children?: ReactNode }) {
  return (
    <div className="boundary-note">
      <ShieldAlert size={15} aria-hidden />
      <span>{children ?? 'Internal PlayPublish approvals are not Google Play approvals and never authorize a Google Play or Play Console action by themselves.'}</span>
    </div>
  )
}

export function Metric({ label, value, detail, link, tone = 'neutral' }: { label: string; value: ReactNode; detail?: ReactNode; link?: string; tone?: Tone }) {
  const body = (
    <>
      <span className="metric-label">{label}</span>
      <strong className={`metric-value tone-text-${tone}`}>{value}</strong>
      {detail && <span className="metric-detail">{detail}</span>}
    </>
  )
  return link ? <a className="metric" href={link}>{body}</a> : <div className="metric">{body}</div>
}

export function KeyValues({ items }: { items: [string, ReactNode][] }) {
  return (
    <dl className="kv">
      {items.map(([key, value]) => (<div key={key}><dt>{key}</dt><dd>{value ?? '—'}</dd></div>))}
    </dl>
  )
}

export function Sha({ value, length = 12 }: { value: string | null | undefined; length?: number }) {
  if (!value) return <span className="muted">—</span>
  return <code className="sha" title={value}>{value.slice(0, length)}</code>
}

export function formatTime(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString()
}

export function NoApplication() {
  return <EmptyState title="Select an application">Choose an application in the top bar to open this workspace.</EmptyState>
}
