import { useEffect, useState } from 'react'
import { Download } from 'lucide-react'
import { downloadBlob, getJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import type { ActivityRecord } from '../app/types'
import { Card, EmptyState, ErrorState, Loading, PageHeader, formatTime, humanize } from '../app/ui'

export default function ActivityPage({ api, appId }: PageContext) {
  const [category, setCategory] = useState('')
  const [query, setQuery] = useState('')
  const [search, setSearch] = useState('')
  const params = new URLSearchParams()
  if (appId) params.set('application_id', appId)
  if (category) params.set('category', category)
  if (search) params.set('q', search)
  const qs = params.toString()
  type Page = { records: ActivityRecord[]; categories: string[]; next_cursor: string | null }
  const feed = useResource(() => getJson<Page>(api, `/activity?limit=100${qs ? `&${qs}` : ''}`), [api, qs], 15000)
  const [error, setError] = useState('')
  // Older pages are fetched with the server cursor and kept until the filters change.
  const [older, setOlder] = useState<{ records: ActivityRecord[]; cursor: string | null } | null>(null)
  const [loadingMore, setLoadingMore] = useState(false)
  useEffect(() => { setOlder(null) }, [qs, api])
  const cursor = older ? older.cursor : feed.data?.next_cursor ?? null
  const records = [...(feed.data?.records ?? []), ...(older?.records ?? [])]
  const loadMore = async () => {
    if (!cursor) return
    setLoadingMore(true)
    try {
      const page = await getJson<Page>(api, `/activity?limit=100&cursor=${encodeURIComponent(cursor)}${qs ? `&${qs}` : ''}`)
      setOlder(previous => ({ records: [...(previous?.records ?? []), ...page.records], cursor: page.next_cursor }))
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : 'Older activity could not be loaded')
    } finally {
      setLoadingMore(false)
    }
  }
  const exportAs = (format: 'json' | 'text') => downloadBlob(api, `/activity/export?format=${format}${qs ? `&${qs}` : ''}`, `playpublish-audit.${format === 'json' ? 'json' : 'txt'}`).catch(failure => setError(String(failure)))
  return (
    <>
      <PageHeader title="Activity and Audit" description="Persistent records from analysis, builds, agents, AI, approvals, publishing, browser actions and reconciliation." actions={<>
        <button type="button" className="btn" onClick={() => void exportAs('json')}><Download size={13} aria-hidden /> Export JSON</button>
        <button type="button" className="btn" onClick={() => void exportAs('text')}><Download size={13} aria-hidden /> Export text</button>
      </>} />
      <Card title="Filters">
        <form className="row wrap" onSubmit={event => { event.preventDefault(); setSearch(query) }} role="search">
          <label className="inline">Category <select value={category} onChange={event => setCategory(event.target.value)}><option value="">All</option>{(feed.data?.categories ?? []).map(item => <option key={item} value={item}>{humanize(item)}</option>)}</select></label>
          <label className="inline">Search <input type="search" value={query} onChange={event => setQuery(event.target.value)} placeholder="agent, commit, state…" /></label>
          <button className="btn">Apply</button>
          {(search || category) && <button type="button" className="btn btn-ghost" onClick={() => { setQuery(''); setSearch(''); setCategory('') }}>Clear</button>}
        </form>
        {error && <p className="field-error">{error}</p>}
      </Card>
      {feed.error && <ErrorState message={feed.error} onRetry={() => void feed.reload()} />}
      {feed.loading && !feed.data && <Loading label="Loading activity" />}
      {feed.data && records.length === 0 && <EmptyState title="No matching activity" />}
      {feed.data && records.length > 0 && (
        <Card title={`Timeline (${records.length}${cursor ? '+' : ''})`} label="Activity timeline">
          <ol className="timeline">
            {records.map(item => (
              <li key={item.id} className={`severity-${item.severity}`}>
                <time>{formatTime(item.at)}</time>
                <span className={`badge tone-${item.severity === 'error' ? 'danger' : item.severity === 'warning' ? 'warning' : 'neutral'}`}>{humanize(item.category)}</span>
                <span>{item.application && <strong>{item.application}: </strong>}{item.summary}{item.actor && <span className="muted"> — {item.actor}</span>}</span>
              </li>
            ))}
          </ol>
          {cursor && <button type="button" className="btn" disabled={loadingMore} onClick={() => void loadMore()}>{loadingMore ? 'Loading…' : 'Load older activity'}</button>}
        </Card>
      )}
    </>
  )
}
