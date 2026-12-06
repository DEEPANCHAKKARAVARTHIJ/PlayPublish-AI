import { useState } from 'react'
import { getJson, sendJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import type { ApprovalItem } from '../app/types'
import { BoundaryNote, Card, EmptyState, ErrorState, KeyValues, Loading, Notice, PageHeader, Sha, StatusBadge, formatTime, humanize } from '../app/ui'

type Center = { pending: ApprovalItem[]; independent: ApprovalItem[]; history: ApprovalItem[]; policy: string }

export const CONSEQUENCES: Record<string, { scope: string; consequence: string; google: string }> = {
  release_signing: { scope: 'Signing profile', consequence: 'Allows release builds to be signed with this key against the expected upload certificate.', google: 'Internal approval — no Google Play effect.' },
  ai_generation_cost: { scope: 'One paid AI generation', consequence: 'Allows one generation for this exact commit, model, input facts and cost ceiling to spend from the monthly budget.', google: 'Internal approval — no Google Play effect.' },
  store_listing: { scope: 'Listing version checksum', consequence: 'Marks this exact listing content as reviewed for a release manifest.', google: 'Internal approval — the Play listing changes only through an approved sync operation.' },
  creative_asset: { scope: 'Asset SHA-256', consequence: 'Marks this exact image as reviewed for a release manifest.', google: 'Internal approval — images reach Play only through an approved upload operation.' },
  compliance_confirmation: { scope: 'Compliance evidence fingerprint', consequence: 'Records internal review of the compliance answers.', google: 'Not a legal determination and not Google Play certification; declarations are made manually in Play Console.' },
  workflow_gate: { scope: 'Release package fingerprint', consequence: 'Records your review of the complete package so preparation can continue.', google: 'Internal approval — never authorizes a Google Play or Play Console action.' },
  external_api_mutation: { scope: 'One Publishing API operation', consequence: 'Changes an open Google Play edit after its own exact preview approval.', google: 'Authorizes a Google Play API change, approved only in the Publishing workspace. Not a Google review decision.' },
  edit_commit: { scope: 'Edit commit', consequence: 'Commits the edit without sending it for review.', google: 'Google Play change, approved only in the Publishing workspace. Review submission remains manual.' },
  browser_action: { scope: 'Browser action plan fingerprint', consequence: 'Lets the visible browser perform the exact approved plan.', google: 'Play Console form changes, approved only in the Play Console workspace.' },
  manual_reconciliation: { scope: 'Uncertain operation', consequence: 'Records what you observed in Play Console and may release the package lock.', google: 'Resolves internal uncertainty only; Google Play state is whatever you observed.' },
}

export function workspaceFor(path: string | null, appId: string | null): string {
  const app = appId ? `?app=${appId}` : ''
  if (!path) return `#/approvals${app}`
  if (path.includes('/signing-profiles')) return `#/builds${app}`
  if (path.includes('/store-listing')) return `#/listings${app}`
  if (path.includes('/assets')) return `#/assets${app}`
  if (path.includes('/compliance')) return `#/compliance${app}`
  if (path.includes('/play-console')) return `#/play-console${app}`
  if (path.includes('/google-play')) return `#/publishing${app}`
  return `#/approvals${app}`
}

function ApprovalCard({ item, appId, appName, onDecide }: { item: ApprovalItem; appId: string; appName: string; onDecide: (item: ApprovalItem, decision: 'approve' | 'reject', acknowledged: boolean) => Promise<void> }) {
  const [acknowledged, setAcknowledged] = useState(false)
  const info = CONSEQUENCES[item.kind] ?? { scope: humanize(item.subject_kind), consequence: item.summary, google: 'Internal approval.' }
  return (
    <article className="card approval-card" aria-label={`${humanize(item.kind)} approval`}>
      <header className="row wrap"><strong>{humanize(item.kind)}</strong><StatusBadge state={item.state} /><span className="muted small">{appName}</span></header>
      <p>{item.summary}</p>
      <KeyValues items={[
        ['Exact scope', `${info.scope}: ${item.subject_id}`], ['Fingerprint', <Sha value={item.fingerprint ?? null} length={24} />],
        ['Requested', formatTime(item.requested_at)], ['Expires', item.expires_at ? formatTime(item.expires_at) : 'no expiry set'],
        ['Consequence', info.consequence], ['Google Play', info.google],
      ]} />
      {item.details && Object.keys(item.details).length > 0 && (
        <details><summary>Source evidence</summary><pre className="log small">{JSON.stringify(item.details, null, 2)}</pre></details>
      )}
      {item.resolvable_here ? (
        <div className="stack">
          <label className="checkbox"><input type="checkbox" checked={acknowledged} onChange={event => setAcknowledged(event.target.checked)} /> I understand this internal approval does not authorize any Google Play or Play Console action.</label>
          <div className="row">
            <button type="button" className="btn btn-primary" disabled={!acknowledged} onClick={() => void onDecide(item, 'approve', acknowledged)}>Approve this {humanize(item.kind)}</button>
            <button type="button" className="btn" disabled={!acknowledged} onClick={() => void onDecide(item, 'reject', acknowledged)}>Reject</button>
          </div>
        </div>
      ) : (
        <p className="row wrap"><span className="muted">Approved only by its owning service.</span> <a className="btn" href={workspaceFor(item.resolution_path, appId)}>Open owning workspace</a></p>
      )}
    </article>
  )
}

export default function Approvals({ api, apps, appId }: PageContext) {
  const scope = appId ? apps.filter(item => item.id === appId) : apps
  const centers = useResource(
    () => Promise.all(scope.map(async app => ({ app, center: await getJson<Center>(api, `/applications/${app.id}/approvals`) }))),
    [api, scope.map(item => item.id).join(',')],
    10000,
  )
  const [message, setMessage] = useState('')
  async function decide(app: { id: string }, item: ApprovalItem, decision: 'approve' | 'reject', acknowledged: boolean) {
    try {
      await sendJson(api, `/applications/${app.id}/approvals/${item.id}/decision`, 'POST', { decision, fingerprint: item.fingerprint ?? null, acknowledge_no_external_authorization: acknowledged })
      setMessage(`${humanize(item.kind)} ${decision === 'approve' ? 'approved' : 'rejected'}. This does not authorize any external action.`)
      await centers.reload()
    } catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Decision failed') }
  }
  const rows = (centers.data ?? []).flatMap(({ app, center }) => [...center.pending, ...center.independent].map(item => ({ app, item })))
  const groups = rows.reduce<Record<string, typeof rows>>((acc, row) => { (acc[row.item.kind] ??= []).push(row); return acc }, {})
  return (
    <>
      <PageHeader title="Approvals" description="Every pending approval with its exact scope, fingerprint and consequence." />
      <BoundaryNote>There is deliberately no “approve all”. Each approval is decided individually by its owning service; internal approvals are never Google Play approvals.</BoundaryNote>
      {message && <Notice>{message}</Notice>}
      {centers.error && <ErrorState message={centers.error} onRetry={() => void centers.reload()} />}
      {centers.loading && !centers.data && <Loading label="Loading approvals" />}
      {centers.data && rows.length === 0 && <EmptyState title="Nothing is waiting for approval" />}
      {Object.entries(groups).map(([kind, items]) => (
        <Card key={kind} title={`${humanize(kind)} (${items.length})`} label={`${humanize(kind)} approvals`}>
          <div className="approval-grid">
            {items.map(({ app, item }) => <ApprovalCard key={`${app.id}-${item.id ?? item.subject_id}-${item.kind}`} item={item} appId={app.id} appName={app.name} onDecide={(target, decision, acknowledged) => decide(app, target, decision, acknowledged)} />)}
          </div>
        </Card>
      ))}
    </>
  )
}
