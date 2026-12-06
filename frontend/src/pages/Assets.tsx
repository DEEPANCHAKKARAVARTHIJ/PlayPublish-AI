import { useEffect, useMemo, useState } from 'react'
import { ArrowDown, ArrowUp, CheckCircle2, X } from 'lucide-react'
import { getJson, sendJson, useResource } from '../app/api'
import type { Api } from '../app/api'
import type { PageContext } from '../app/App'
import { BoundaryNote, Card, EmptyState, ErrorState, Loading, NoApplication, Notice, PageHeader, Sha, StatusBadge } from '../app/ui'
import CreativeAssets from '../ui/CreativeAssets'

export type Asset = {
  id: string; kind: string; sha256: string; size_bytes: number; approved: boolean; integrity_valid: boolean
  provenance: Record<string, unknown> & { origin?: string; release_binding?: { run_id: string; commit_sha: string } }
  findings?: { code: string; severity: string; details: string }[]; validation?: { findings?: { severity: string }[] }
}

/** Generated canvases are never presented as captured gameplay. */
export function provenanceLabel(asset: Asset): { label: string; className: string } {
  if (asset.kind === 'actual-gameplay-capture') return { label: 'Actual gameplay screenshot', className: 'tone-success' }
  if (asset.kind === 'user-source') return { label: 'User artwork', className: 'tone-info' }
  return { label: 'Generated marketing graphic', className: 'tone-neutral' }
}

const ORDER_KEY = (appId: string) => `playpublish-release-assets-${appId}`

export function readReleaseSelection(appId: string): string[] {
  try { return JSON.parse(window.localStorage.getItem(ORDER_KEY(appId)) ?? '[]') } catch { return [] }
}

export function moveItem<T>(items: T[], index: number, delta: number): T[] {
  const target = index + delta
  if (target < 0 || target >= items.length) return items
  const copy = [...items]
  const [item] = copy.splice(index, 1)
  copy.splice(target, 0, item)
  return copy
}

function Preview({ api, appId, asset }: { api: Api; appId: string; asset: Asset }) {
  const [url, setUrl] = useState<string | null>(null)
  useEffect(() => {
    let objectUrl: string | null = null
    let cancelled = false
    void api(`/applications/${appId}/assets/${asset.id}/download`).then(async response => {
      if (!response.ok || cancelled) return
      objectUrl = URL.createObjectURL(await response.blob())
      setUrl(objectUrl)
    })
    return () => { cancelled = true; if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [api, appId, asset.id])
  const className = asset.kind === 'icon' ? 'preview icon' : asset.kind === 'feature-graphic' ? 'preview feature' : asset.kind.includes('tablet') ? 'preview tablet' : 'preview phone'
  return url ? <img className={className} src={url} alt={`${provenanceLabel(asset).label}: ${asset.kind}`} /> : <div className={`${className} placeholder`} aria-hidden />
}

export default function Assets({ api, appId, app }: PageContext) {
  const assets = useResource(appId ? () => getJson<Asset[]>(api, `/applications/${appId}/assets`) : null, [api, appId])
  const [filter, setFilter] = useState<'all' | 'gameplay' | 'artwork' | 'generated'>('all')
  const [release, setRelease] = useState('all')
  const [order, setOrder] = useState<string[]>([])
  const [message, setMessage] = useState('')
  const [approving, setApproving] = useState<string | null>(null)
  const [approvals, setApprovals] = useState(0)
  useEffect(() => { if (appId) setOrder(readReleaseSelection(appId)) }, [appId])
  const releases = useMemo(() => [...new Set((assets.data ?? []).map(item => item.provenance?.release_binding?.commit_sha).filter(Boolean) as string[])], [assets.data])
  if (!appId) return <><PageHeader title="Creative Assets" /><NoApplication /></>

  const visible = (assets.data ?? []).filter(item => {
    const kind = item.kind === 'actual-gameplay-capture' ? 'gameplay' : item.kind === 'user-source' ? 'artwork' : 'generated'
    const bound = item.provenance?.release_binding?.commit_sha
    return (filter === 'all' || filter === kind) && (release === 'all' || bound === release || (release === 'unbound' && !bound))
  })
  const byId = new Map((assets.data ?? []).map(item => [item.id, item]))
  const selection = order.filter(id => byId.get(id)?.approved)
  const persist = (next: string[]) => {
    setOrder(next)
    try { window.localStorage.setItem(ORDER_KEY(appId), JSON.stringify(next)) } catch { /* selection kept for this view */ }
  }
  async function approve(asset: Asset) {
    setApproving(asset.id)
    try { await sendJson(api, `/applications/${appId}/assets/${asset.id}/approve`, 'POST'); setMessage(`${asset.kind} approved against SHA-256 ${asset.sha256.slice(0, 12)}.`); await assets.reload(); setApprovals(value => value + 1) }
    catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Approval failed') }
    finally { setApproving(null) }
  }

  return (
    <>
      <PageHeader title="Creative Assets" description={`Store graphics for ${app?.name ?? 'this application'} with explicit provenance.`} />
      <BoundaryNote>Asset approval is internal and checksum-bound. Images reach Google Play only through an approved Publishing image operation.</BoundaryNote>
      {message && <Notice>{message}</Notice>}
      <Card title="Release asset selection and order" label="Release asset order">
        <p className="muted">Approved assets in the order they should appear for the next release manifest. The Publishing manifest form preselects this order.</p>
        {selection.length === 0 ? <p className="muted">No approved assets selected yet. Use “Add to release” in the gallery.</p> : (
          <ol className="order-list">
            {selection.map((id, index) => {
              const asset = byId.get(id)!
              return (
                <li key={id}>
                  <span><strong>{index + 1}.</strong> {asset.kind} <span className={`badge ${provenanceLabel(asset).className}`}>{provenanceLabel(asset).label}</span> <Sha value={asset.sha256} /></span>
                  <span className="row">
                    <button type="button" className="btn btn-ghost" aria-label={`Move ${asset.kind} ${index + 1} up`} disabled={index === 0} onClick={() => persist(moveItem(selection, index, -1))}><ArrowUp size={13} /></button>
                    <button type="button" className="btn btn-ghost" aria-label={`Move ${asset.kind} ${index + 1} down`} disabled={index === selection.length - 1} onClick={() => persist(moveItem(selection, index, 1))}><ArrowDown size={13} /></button>
                    <button type="button" className="btn btn-ghost" aria-label={`Remove ${asset.kind} ${index + 1} from release`} onClick={() => persist(selection.filter(item => item !== id))}><X size={13} /></button>
                  </span>
                </li>
              )
            })}
          </ol>
        )}
      </Card>
      <Card title="Asset gallery" actions={<div className="row wrap">
        <label className="inline">Provenance <select value={filter} onChange={event => setFilter(event.target.value as typeof filter)}><option value="all">All</option><option value="gameplay">Actual gameplay</option><option value="artwork">User artwork</option><option value="generated">Generated graphics</option></select></label>
        <label className="inline">Release <select value={release} onChange={event => setRelease(event.target.value)}><option value="all">All</option><option value="unbound">Not release-bound</option>{releases.map(item => <option key={item} value={item}>commit {item.slice(0, 12)}</option>)}</select></label>
      </div>}>
        {assets.error && <ErrorState message={assets.error} onRetry={() => void assets.reload()} />}
        {assets.loading && !assets.data && <Loading label="Loading assets" />}
        {assets.data && visible.length === 0 && <EmptyState title="No assets match">Generate assets below or with Prepare Release.</EmptyState>}
        <div className="gallery">
          {visible.slice(0, 48).map(asset => {
            const tag = provenanceLabel(asset)
            const errors = (asset.findings ?? []).filter(item => item.severity === 'error')
            return (
              <figure key={asset.id} className="asset-card">
                <Preview api={api} appId={appId} asset={asset} />
                <figcaption>
                  <span className="row"><strong>{asset.kind}</strong><span className={`badge ${tag.className}`}>{tag.label}</span></span>
                  <span className="row small"><Sha value={asset.sha256} /> {asset.integrity_valid ? <StatusBadge state="passed" label="integrity ok" /> : <StatusBadge state="failed" label="integrity failed" />}</span>
                  {asset.provenance?.release_binding && <span className="muted small">Bound to release commit <Sha value={asset.provenance.release_binding.commit_sha} /></span>}
                  {(asset.findings ?? []).length > 0 && <ul className="findings small">{(asset.findings ?? []).slice(0, 3).map(item => <li key={item.code} className={`severity-${item.severity}`}>{item.severity}: {item.details}</li>)}</ul>}
                  <span className="row">
                    {asset.approved ? <StatusBadge state="approved" /> : <button type="button" className="btn" disabled={approving !== null || errors.length > 0 || !asset.integrity_valid} onClick={() => void approve(asset)}><CheckCircle2 size={13} aria-hidden /> Approve</button>}
                    {asset.approved && !selection.includes(asset.id) && <button type="button" className="btn btn-ghost" onClick={() => persist([...selection, asset.id])}>Add to release</button>}
                  </span>
                </figcaption>
              </figure>
            )
          })}
        </div>
      </Card>
      <div className="legacy"><CreativeAssets applicationId={appId} applicationName={app?.name ?? ''} api={api} approvalInGallery refreshToken={approvals} onChanged={() => void assets.reload()} /></div>
    </>
  )
}
