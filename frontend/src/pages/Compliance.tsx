import { getJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import { BoundaryNote, Card, EmptyState, ErrorState, Loading, NoApplication, Notice, PageHeader, Sha, StatusBadge } from '../app/ui'
import ComplianceWorkspace from '../ui/ComplianceWorkspace'

type Report = {
  id: string; commit_sha: string | null; readiness: string; approved_internally: boolean; approval_stale: boolean
  readiness_details: { missing?: string[]; contradictions?: string[]; unknown_data_practices?: boolean }
  questionnaires: Record<string, Record<string, unknown>>
  confirmations: Record<string, { value: unknown; evidence?: string }>
  privacy_policy: { version: number } | null
  policy_sources: { title?: string; url?: string; source_url?: string }[]
  sdk_disclosures: { sdk_name: string; status?: string }[]
}

export type ChecklistItem = { id: string; label: string; done: boolean; detail: string }

const MATCHERS: [string, string, RegExp][] = [
  ['data_safety', 'Data Safety questionnaire', /data safety|collection, sharing|encryption|deletion request/i],
  ['privacy_policy', 'Privacy policy', /privacy policy|reachable url/i],
  ['hosting', 'Hosting verification', /global accessibility|non-editability|hosting/i],
  ['audience', 'Target audience', /target audience/i],
  ['families', 'Families review', /child|families|audience review has unanswered/i],
  ['content_rating', 'Content rating preparation', /content rating/i],
  ['ads', 'Ads declaration', /contains ads|advertising/i],
  ['app_access', 'App access', /login|reviewer access|app access/i],
  ['account_deletion', 'Account deletion (if accounts exist)', /account deletion/i],
  ['identity', 'Developer identity and privacy contact', /developer or company|privacy contact/i],
  ['sdk', 'SDK disclosure', /sdk/i],
]

/** Builds the guided checklist strictly from the server's readiness findings. */
export function buildChecklist(report: Report): ChecklistItem[] {
  const missing = report.readiness_details?.missing ?? []
  const items = MATCHERS.map(([id, label, pattern]) => {
    const related = missing.filter(item => pattern.test(item))
    return { id, label, done: related.length === 0, detail: related.join(' ') || 'No outstanding server findings for this item.' }
  })
  const policyMissing = !report.privacy_policy
  if (policyMissing) {
    const policy = items.find(item => item.id === 'privacy_policy')!
    policy.done = false
    policy.detail = 'No privacy policy version has been generated yet.'
  }
  return items
}

export default function Compliance({ api, appId }: PageContext) {
  const reports = useResource(appId ? () => getJson<{ id: string }[]>(api, `/applications/${appId}/compliance`) : null, [api, appId])
  const latestId = reports.data?.[0]?.id
  const report = useResource(appId && latestId ? () => getJson<Report>(api, `/applications/${appId}/compliance/${latestId}`) : null, [api, appId, latestId])
  if (!appId) return <><PageHeader title="Compliance" /><NoApplication /></>
  const data = report.data
  const checklist = data ? buildChecklist(data) : []
  const done = checklist.filter(item => item.done).length
  return (
    <>
      <PageHeader title="Compliance" description="Guided preparation from verified analysis and developer-confirmed facts." />
      <BoundaryNote>Compliance preparation is not a legal determination and is not Google Play certification. Internal approval does not submit any declaration.</BoundaryNote>
      {reports.error && <ErrorState message={reports.error} onRetry={() => void reports.reload()} />}
      {(reports.loading || report.loading) && !data && latestId !== undefined && <Loading label="Loading compliance report" />}
      {reports.data && reports.data.length === 0 && <EmptyState title="No compliance report yet">Create one below or run Prepare Release.</EmptyState>}
      {data && (
        <div className="grid-2">
          <Card title={`Checklist · ${done} of ${checklist.length} clear`} label="Compliance checklist" actions={<StatusBadge state={data.approved_internally && !data.approval_stale ? 'approved_internally' : data.readiness} />}>
            <ul className="checklist">
              {checklist.map(item => (
                <li key={item.id} className={item.done ? 'done' : 'open'}>
                  <span aria-hidden>{item.done ? '✓' : '○'}</span>
                  <div><strong>{item.label}</strong><p className="muted small">{item.detail}</p></div>
                </li>
              ))}
            </ul>
            <p className="muted small">Report <Sha value={data.id} /> at commit <Sha value={data.commit_sha} />. Items reflect server-side readiness findings only.</p>
          </Card>
          <div className="stack">
            <Card title="Missing confirmations">
              {(data.readiness_details?.missing ?? []).length ? <ul className="missing">{data.readiness_details.missing!.map(item => <li key={item}>{item}</li>)}</ul> : <p>No missing confirmations.</p>}
              {data.readiness_details?.unknown_data_practices && <Notice tone="warning">Data practices are unknown. Static analysis cannot establish runtime collection; confirm them explicitly.</Notice>}
            </Card>
            <Card title="Contradictory answers">
              {(data.readiness_details?.contradictions ?? []).length ? <ul className="missing">{data.readiness_details.contradictions!.map(item => <li key={item}>{item}</li>)}</ul> : <p className="muted">No contradictions detected.</p>}
            </Card>
            <Card title="SDK disclosure">
              {data.sdk_disclosures.length ? <ul className="status-list">{data.sdk_disclosures.map(item => <li key={item.sdk_name}><span>{item.sdk_name}</span><StatusBadge state={item.status ?? 'pending'} /></li>)}</ul> : <p className="muted">No third-party SDKs detected by static analysis.</p>}
            </Card>
            <Card title="Policy references">
              <ul className="links">{data.policy_sources.map((item, index) => { const url = item.url ?? item.source_url; return <li key={index}>{url ? <a href={url} target="_blank" rel="noreferrer noopener">{item.title ?? url}</a> : item.title}</li> })}</ul>
              <p className="muted small">References are recorded sources, not proof that the hosted policy text was compared.</p>
            </Card>
          </div>
        </div>
      )}
      <div className="legacy"><ComplianceWorkspace applicationId={appId} api={api} /></div>
    </>
  )
}
