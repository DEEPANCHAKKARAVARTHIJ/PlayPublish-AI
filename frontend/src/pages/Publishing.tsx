import { useState } from 'react'
import { getJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import { BoundaryNote, Card, EmptyState, ErrorState, KeyValues, NoApplication, Notice, PageHeader, Sha, StatusBadge, humanize } from '../app/ui'
import PublishingWorkspace from '../ui/PublishingWorkspace'

type Connection = { mode: string; package_name: string; status: string; credential_configured: boolean; connection_approved: boolean; last_checked_at: string | null; last_error_code: string | null }
type ManifestRow = { id: string; package_name: string; commit_sha: string; version_code: number; version_name: string; track: string; fingerprint: string; approved: boolean; created_at: string }
type ManifestDetail = { id: string; manifest: { execution_mode?: string; required_operations?: string[]; listing_versions?: { locale: string }[] }; fingerprint: string; approved: boolean }
export type PublishingJob = { id: string; manifest_id: string; operation: string; state: string; mode: string; progress: string; error_code: string | null; created_at: string }

export const STAGES: { id: string; label: string; operation?: string; optional?: boolean }[] = [
  { id: 'prepared', label: 'Prepared' },
  { id: 'approved', label: 'Approved' },
  { id: 'edit', label: 'Edit created', operation: 'create_edit' },
  { id: 'bundle', label: 'Bundle uploaded', operation: 'upload_aab' },
  { id: 'listings', label: 'Listings synchronized', operation: 'sync_listing' },
  { id: 'assets', label: 'Assets synchronized', operation: 'upload_image', optional: true },
  { id: 'track', label: 'Track assigned', operation: 'update_track' },
  { id: 'validated', label: 'Edit validated', operation: 'validate_edit' },
  { id: 'commit_authorized', label: 'Commit authorized' },
  { id: 'committed', label: 'Edit committed', operation: 'commit_edit' },
  { id: 'reconciled', label: 'External state reconciled', operation: 'reconcile' },
]

export type StageState = 'done' | 'active' | 'failed' | 'unknown' | 'pending' | 'not_required'

/** Derives each publishing stage from persisted manifest and job records only. */
export function deriveStages(manifest: { approved: boolean; required_operations?: string[] } | null, jobs: PublishingJob[]): Record<string, StageState> {
  const result: Record<string, StageState> = {}
  const latest = (operation: string) => jobs.filter(job => job.operation === operation).sort((a, b) => b.created_at.localeCompare(a.created_at))[0]
  STAGES.forEach(stage => {
    if (stage.id === 'prepared') { result[stage.id] = manifest ? 'done' : 'pending'; return }
    if (stage.id === 'approved') { result[stage.id] = manifest?.approved ? 'done' : 'pending'; return }
    if (stage.id === 'commit_authorized') { result[stage.id] = latest('commit_edit') ? 'done' : 'pending'; return }
    if (stage.optional && manifest && !(manifest.required_operations ?? []).includes(stage.operation!)) { result[stage.id] = 'not_required'; return }
    const job = latest(stage.operation!)
    if (!job) result[stage.id] = 'pending'
    else if (job.state === 'completed') result[stage.id] = 'done'
    else if (['unknown', 'blocked'].includes(job.state)) result[stage.id] = 'unknown'
    else if (['failed', 'cancelled'].includes(job.state)) result[stage.id] = 'failed'
    else result[stage.id] = 'active'
  })
  return result
}

const STAGE_TONE: Record<StageState, string> = { done: 'completed', active: 'running', failed: 'failed', unknown: 'unknown_external_outcome', pending: 'not_started', not_required: 'skipped' }

export default function Publishing({ api, appId, app }: PageContext) {
  const connection = useResource(appId ? () => getJson<Connection>(api, `/applications/${appId}/google-play/connection`).catch(() => null as unknown as Connection) : null, [api, appId])
  const manifests = useResource(appId ? () => getJson<ManifestRow[]>(api, `/applications/${appId}/google-play/manifests`) : null, [api, appId], 10000)
  const jobs = useResource(appId ? () => getJson<PublishingJob[]>(api, `/applications/${appId}/google-play/jobs`) : null, [api, appId], 5000)
  const [manifestId, setManifestId] = useState<string>('')
  const selected = manifests.data?.find(item => item.id === manifestId) ?? manifests.data?.[0] ?? null
  const detail = useResource(appId && selected ? () => getJson<ManifestDetail>(api, `/applications/${appId}/google-play/manifests/${selected.id}`) : null, [api, appId, selected?.id])
  if (!appId) return <><PageHeader title="Publishing" /><NoApplication /></>
  const manifestJobs = (jobs.data ?? []).filter(job => job.manifest_id === selected?.id)
  const stages = deriveStages(selected ? { approved: selected.approved, required_operations: detail.data?.manifest.required_operations } : null, manifestJobs)
  const uncertain = manifestJobs.filter(job => ['unknown', 'blocked'].includes(job.state))
  return (
    <>
      <PageHeader title="Publishing" description="Release-specific control center. Every Google Play operation keeps its own preview and approval." />
      <BoundaryNote>No production rollout is available. Committing an edit never sends it for review; review submission remains a manual Play Console action. A committed edit is not a Google Play approval.</BoundaryNote>
      {app?.simulated && <Notice tone="simulated">Simulated applications can never produce a release manifest or publish.</Notice>}
      <div className="grid-2">
        <Card title="Connection and identity">
          {connection.data ? (
            <KeyValues items={[
              ['Mode', <StatusBadge state={connection.data.mode === 'live' ? 'configured' : 'not_configured'} label={connection.data.mode} />],
              ['Package identity', connection.data.package_name], ['Connection', <StatusBadge state={connection.data.status} />],
              ['Credential readiness', connection.data.credential_configured ? 'configured on the backend (never sent to the browser)' : 'not configured'],
              ['Connection test approved', connection.data.connection_approved ? 'yes' : 'no'], ['Last error', connection.data.last_error_code],
            ]} />
          ) : <p className="muted">No Google Play connection configured. Mock mode makes no network requests.</p>}
          <p className="muted small">Live publishing has not been verified with real credentials.</p>
        </Card>
        <Card title="Immutable release manifest" actions={manifests.data && manifests.data.length > 1 ? <label className="inline">Manifest <select value={selected?.id ?? ''} onChange={event => setManifestId(event.target.value)}>{manifests.data.map(item => <option key={item.id} value={item.id}>{item.version_name} · {item.fingerprint.slice(0, 10)}</option>)}</select></label> : undefined}>
          {manifests.error && <ErrorState message={manifests.error} />}
          {selected ? (
            <KeyValues items={[
              ['Fingerprint', <Sha value={selected.fingerprint} length={24} />], ['Package', selected.package_name], ['Commit', <Sha value={selected.commit_sha} />],
              ['Version', `${selected.version_name} (${selected.version_code})`], ['Track', selected.track],
              ['Execution mode', detail.data?.manifest.execution_mode ?? '—'], ['Locales', (detail.data?.manifest.listing_versions ?? []).map(item => item.locale).join(', ') || '—'],
              ['Internal approval', selected.approved ? 'approved' : 'not approved'],
            ]} />
          ) : <EmptyState title="No release manifest">Prepare one below from validated, approved evidence.</EmptyState>}
        </Card>
      </div>
      <Card title="Publishing state machine" label="Publishing state machine">
        <ol className="state-machine">
          {STAGES.map(stage => (
            <li key={stage.id} className={`stage stage-${stages[stage.id]}`}>
              <StatusBadge state={STAGE_TONE[stages[stage.id]]} label={humanize(stages[stage.id])} />
              <span>{stage.label}</span>
            </li>
          ))}
        </ol>
        {uncertain.length > 0 && <Notice tone="danger">{uncertain.length} operation(s) have an unknown outcome. The package stays locked until you reconcile them with evidence from Play Console; they are never retried automatically.</Notice>}
        <p className="muted small">Manual review requirement: after an edit is committed, review the changes in Play Console and send them for review yourself.</p>
      </Card>
      <div className="legacy"><PublishingWorkspace applicationId={appId} packageName={app?.package_name ?? null} api={api} /></div>
    </>
  )
}
