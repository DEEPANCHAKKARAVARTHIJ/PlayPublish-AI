import { getJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import { href } from '../app/router'
import { Card, EmptyState, ErrorState, Loading, ModeBadge, NoApplication, PageHeader, Sha, StatusBadge, formatTime } from '../app/ui'
import WorkflowMonitor from './WorkflowMonitor'

type RunSummary = { id: string; template_name: string; execution_mode: string; simulated: boolean; state: string; progress: string; commit_sha: string | null; created_at: string }

export default function Workflows({ api, appId, app, route }: PageContext) {
  const runs = useResource(appId ? () => getJson<RunSummary[]>(api, `/applications/${appId}/orchestration/runs`) : null, [api, appId], 5000)
  if (!appId) return <><PageHeader title="Workflows" /><NoApplication /></>
  const runId = route.id ?? runs.data?.[0]?.id
  return (
    <>
      <PageHeader title="Workflows" description={`Persistent orchestration runs for ${app?.name ?? 'this application'}.`} actions={<a className="btn btn-primary" href={href('prepare', undefined, { app: appId })}>Prepare Release</a>} />
      {runs.error && <ErrorState message={runs.error} onRetry={() => void runs.reload()} />}
      {runs.loading && !runs.data && <Loading label="Loading workflow history" />}
      {runs.data && runs.data.length === 0 && <EmptyState title="No workflows yet" action={<a className="btn btn-primary" href={href('prepare', undefined, { app: appId })}>Prepare Release</a>}>Start the guided release preparation to create one.</EmptyState>}
      {runs.data && runs.data.length > 0 && (
        <div className="split">
          <Card title="Execution history" className="run-list">
            <ul className="select-list">
              {runs.data.map(item => (
                <li key={item.id}>
                  <a href={href('workflows', item.id, { app: appId })} aria-current={item.id === runId ? 'true' : undefined} className={item.id === runId ? 'selected' : ''}>
                    <span className="row"><strong>{item.template_name}</strong><ModeBadge simulated={item.simulated} /></span>
                    <span className="row"><StatusBadge state={item.state} /><Sha value={item.commit_sha} /></span>
                    <span className="muted small">{formatTime(item.created_at)} · {item.progress}</span>
                  </a>
                </li>
              ))}
            </ul>
          </Card>
          <div>{runId && <WorkflowMonitor key={runId} api={api} applicationId={appId} runId={runId} />}</div>
        </div>
      )}
    </>
  )
}
