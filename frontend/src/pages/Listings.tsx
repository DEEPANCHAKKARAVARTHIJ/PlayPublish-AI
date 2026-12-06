import { useEffect, useMemo, useState } from 'react'
import { Save } from 'lucide-react'
import { getJson, sendJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import { BoundaryNote, Card, EmptyState, ErrorState, Loading, NoApplication, Notice, PageHeader, Sha, StatusBadge } from '../app/ui'
import { StoreListings } from '../ui/StoreListings'

export type ListingContent = {
  title: string; short_description: string; full_description: string; category: string; keywords: string[]; tags: string[]
  release_notes: string; feature_highlights: string[]; screenshot_captions: string[]; localization_draft?: Record<string, Record<string, string>>
}
export type ListingVersion = {
  id: string; version_number: number; locale: string; content: ListingContent; approved: boolean; source_commit_sha: string | null
  content_sha256: string; provider: string; model: string; created_at: string
  findings: { severity: string; code: string; message: string; field_name: string | null }[]
}

export const LIMITS = { title: 30, short_description: 80, full_description: 4000 } as const
type LimitedField = keyof typeof LIMITS

export function CharCounter({ value, limit }: { value: string; limit: number }) {
  const length = [...(value ?? '')].length
  return <span className={length > limit ? 'counter over' : 'counter'} aria-live="polite">{length}/{limit}</span>
}

export function compareListings(previous: ListingContent | null, proposed: ListingContent): { field: LimitedField | 'category' | 'release_notes'; before: string; after: string; changed: boolean }[] {
  return (['title', 'short_description', 'full_description', 'category', 'release_notes'] as const).map(field => {
    const before = previous ? String(previous[field] ?? '') : ''
    const after = String(proposed[field] ?? '')
    return { field, before, after, changed: before !== after }
  })
}

export function PlayPreview({ content, appName }: { content: ListingContent; appName: string }) {
  return (
    <article className="play-preview" aria-label="Store listing preview">
      <header><span className="play-icon" aria-hidden>{(content.title || appName).slice(0, 1)}</span><div><h3>{content.title || appName}</h3><small>{content.category || 'Category not set'}</small></div></header>
      <p className="play-short">{content.short_description}</p>
      <p className="play-full">{content.full_description}</p>
      {content.release_notes && <><h4>What&apos;s new</h4><p>{content.release_notes}</p></>}
      <small className="muted">Preview only: rendering on Google Play may differ.</small>
    </article>
  )
}

function ListingReview({ api, appId, appName }: { api: PageContext['api']; appId: string; appName: string }) {
  // Polls so approvals and new versions made in the workspace below appear here too.
  const data = useResource(() => getJson<{ drafts: { versions: ListingVersion[] }[] }>(api, `/applications/${appId}/store-listing`), [api, appId], 5000)
  const versions = useMemo(() => (data.data?.drafts ?? []).flatMap(draft => draft.versions).sort((a, b) => b.created_at.localeCompare(a.created_at)), [data.data])
  const locales = [...new Set(versions.map(item => item.locale))]
  const [locale, setLocale] = useState<string>('')
  const [versionId, setVersionId] = useState<string>('')
  const current = versions.find(item => item.id === versionId) ?? versions.find(item => item.locale === (locale || locales[0])) ?? null
  const previous = current ? versions.filter(item => item.locale === current.locale && item.created_at < current.created_at)[0] ?? null : null
  const [draft, setDraft] = useState<ListingContent | null>(null)
  const [editLocale, setEditLocale] = useState('')
  const [message, setMessage] = useState('')
  useEffect(() => { setDraft(current ? structuredClone(current.content) : null) }, [current?.id])
  if (data.error) return <ErrorState message={data.error} onRetry={() => void data.reload()} />
  if (data.loading && !data.data) return <Loading label="Loading listing versions" />
  if (!versions.length || !current || !draft) return <EmptyState title="No listing versions yet">Generate a listing below or with Prepare Release.</EmptyState>

  const set = (field: keyof ListingContent, value: string) => setDraft({ ...draft, [field]: value })
  const localized = draft.localization_draft ?? {}
  const setLocalized = (field: string, value: string) => setDraft({ ...draft, localization_draft: { ...localized, [editLocale]: { ...(localized[editLocale] ?? {}), [field]: value } } })
  async function save() {
    if (!draft || !current) return
    try {
      await sendJson(api, `/applications/${appId}/store-listing/versions/${current.id}`, 'PUT', { ...draft, localization_draft: draft.localization_draft ?? {} })
      setMessage('Saved. The content checksum changed, so this version needs approval again before release.')
      await data.reload()
    } catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Save failed') }
  }

  return (
    <div className="stack">
      <Card title="Listing versions" actions={<label className="inline">Locale <select value={current.locale} onChange={event => { setLocale(event.target.value); setVersionId('') }}>{locales.map(item => <option key={item}>{item}</option>)}</select></label>}>
        <ul className="chips">
          {versions.filter(item => item.locale === current.locale).map(item => (
            <li key={item.id}><button type="button" className={item.id === current.id ? 'chip selected' : 'chip'} aria-pressed={item.id === current.id} onClick={() => setVersionId(item.id)}>v{item.version_number} <StatusBadge state={item.approved ? 'approved' : 'draft'} /></button></li>
          ))}
        </ul>
        <p className="muted small">Commit <Sha value={current.source_commit_sha} /> · {current.provider}/{current.model} · checksum <Sha value={current.content_sha256} /></p>
        {current.approved && <Notice tone="success">Approved versions are immutable. Create a new version in the workspace below to revise it.</Notice>}
      </Card>
      <div className="grid-2">
        <Card title="Editor" label="Listing editor">
          <fieldset disabled={current.approved} className="form-grid single">
            {(Object.keys(LIMITS) as LimitedField[]).map(field => (
              <label key={field}>{field.replace(/_/g, ' ')} <CharCounter value={draft[field]} limit={LIMITS[field]} />
                {field === 'full_description'
                  ? <textarea rows={8} value={draft[field]} onChange={event => set(field, event.target.value)} />
                  : <input value={draft[field]} onChange={event => set(field, event.target.value)} />}
              </label>
            ))}
            <label>Release notes <CharCounter value={draft.release_notes} limit={500} /><textarea rows={3} value={draft.release_notes} onChange={event => set('release_notes', event.target.value)} /></label>
          </fieldset>
          <h3>Localization editor</h3>
          <div className="row wrap">
            <label className="inline">Locale <select value={editLocale} onChange={event => setEditLocale(event.target.value)}><option value="">Select</option>{['en-GB', 'hi-IN', 'ta-IN', 'es-ES', 'fr-FR'].filter(item => item !== current.locale).map(item => <option key={item}>{item}</option>)}</select></label>
          </div>
          {editLocale && (
            <fieldset disabled={current.approved} className="form-grid single" aria-label={`${editLocale} localization`}>
              {(Object.keys(LIMITS) as LimitedField[]).map(field => (
                <label key={field}>{editLocale} {field.replace(/_/g, ' ')} <CharCounter value={localized[editLocale]?.[field] ?? ''} limit={LIMITS[field]} />
                  <input value={localized[editLocale]?.[field] ?? ''} onChange={event => setLocalized(field, event.target.value)} />
                </label>
              ))}
            </fieldset>
          )}
          {!current.approved && <button type="button" className="btn btn-primary" onClick={() => void save()}><Save size={13} aria-hidden /> Save version</button>}
          {message && <Notice>{message}</Notice>}
        </Card>
        <div className="stack">
          <Card title="Preview"><PlayPreview content={draft} appName={appName} /></Card>
          <Card title={previous ? `Changes since v${previous.version_number}` : 'Changes'} label="Existing versus proposed">
            {previous ? (
              <table className="table compare"><thead><tr><th>Field</th><th>Existing</th><th>Proposed</th></tr></thead>
                <tbody>{compareListings(previous.content, draft).map(row => <tr key={row.field} className={row.changed ? 'changed' : ''}><td>{row.field.replace(/_/g, ' ')}</td><td>{row.before || '—'}</td><td>{row.after || '—'}{row.changed && <span className="badge tone-warning">changed</span>}</td></tr>)}</tbody>
              </table>
            ) : <p className="muted">This is the first version for {current.locale}; the live Play listing is compared during Publishing previews.</p>}
          </Card>
          <Card title="Validation findings">
            {current.findings.length ? <ul className="findings">{current.findings.map(item => <li key={`${item.code}-${item.field_name}`} className={`severity-${item.severity}`}><StatusBadge state={item.severity === 'error' ? 'failed' : 'pending'} label={item.severity} /> {item.message}</li>)}</ul> : <p className="muted">No findings.</p>}
          </Card>
        </div>
      </div>
    </div>
  )
}

export default function Listings({ api, appId, app }: PageContext) {
  if (!appId) return <><PageHeader title="Store Listings" /><NoApplication /></>
  return (
    <>
      <PageHeader title="Store Listings" description="Evidence-bound listing versions, localizations and checksum-bound approval." />
      <BoundaryNote>Approving a listing here is an internal, checksum-bound approval. It does not change Google Play; synchronization needs its own approved Publishing operation.</BoundaryNote>
      <ListingReview api={api} appId={appId} appName={app?.name ?? ''} />
      <div className="legacy"><StoreListings applicationId={appId} api={api} /></div>
    </>
  )
}
