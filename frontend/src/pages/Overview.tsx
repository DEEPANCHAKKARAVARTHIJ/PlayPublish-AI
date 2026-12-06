import { getJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import type { ActivityRecord } from '../app/types'
import { Card, ErrorState, Loading, Metric, PageHeader, StatusBadge, formatTime } from '../app/ui'

type OverviewData = {
  applications: { total: number; simulated: number; real: number; link: string }
  workflows: { active: number; completed: number; failed: number; waiting_approval: number; link: string }
  builds: { queued: number; running: number; artifacts_awaiting_validation: number; real_android_acceptance: string; link: string }
  approvals: { workflow_pending: number; independent_pending: number; total: number; link: string }
  compliance: { blocked_applications: number; blockers: { application_id: string; application: string; readiness: string; missing: number }[]; link: string }
  publishing: { manifests: number; approved_manifests: number; verified_connections: number; uncertain_operations: number; blocked_package_locks: number; live_publishing_verified: boolean; link: string }
  ai: { mode: string; month: string; budget_usd: number; reserved_usd: number; spent_usd: number; generations_this_month: number; link: string }
  workers: { id: string; label: string; state: string }[]
  devices: { adb_available: boolean; devices: { serial: string; profile: string }[]; link: string }
  browser: { playwright_available: boolean; browser_binary_available: boolean; live_enabled: boolean; active_sessions: number; link: string }
  recent_activity: ActivityRecord[]
}

export default function Overview({ api }: PageContext) {
  const overview = useResource(() => getJson<OverviewData>(api, '/overview'), [api], 15000)
  const data = overview.data
  return (
    <>
      <PageHeader title="Overview" description="Live status from persistent records. Nothing here is estimated or simulated unless labelled." />
      {overview.error && <ErrorState message={overview.error} onRetry={() => void overview.reload()} />}
      {!data && !overview.error && <Loading label="Loading overview" />}
      {data && (
        <>
          <div className="metric-grid">
            <Metric label="Applications" value={data.applications.total} detail={`${data.applications.real} real · ${data.applications.simulated} simulated`} link={data.applications.link} />
            <Metric label="Active workflows" value={data.workflows.active} detail={`${data.workflows.waiting_approval} waiting for approval`} link={data.workflows.link} tone={data.workflows.active ? 'info' : 'neutral'} />
            <Metric label="Completed workflows" value={data.workflows.completed} detail={`${data.workflows.failed} failed`} link={data.workflows.link} tone="success" />
            <Metric label="Artifacts awaiting validation" value={data.builds.artifacts_awaiting_validation} detail={`${data.builds.running} running · ${data.builds.queued} queued`} link={data.builds.link} tone={data.builds.artifacts_awaiting_validation ? 'warning' : 'neutral'} />
            <Metric label="Pending approvals" value={data.approvals.total} detail={`${data.approvals.workflow_pending} workflow · ${data.approvals.independent_pending} owning services`} link={data.approvals.link} tone={data.approvals.total ? 'warning' : 'neutral'} />
            <Metric label="Compliance blockers" value={data.compliance.blocked_applications} detail="Applications with unresolved confirmations" link={data.compliance.link} tone={data.compliance.blocked_applications ? 'warning' : 'neutral'} />
            <Metric label="Release manifests" value={data.publishing.manifests} detail={`${data.publishing.approved_manifests} approved · ${data.publishing.verified_connections} verified connection(s)`} link={data.publishing.link} />
            <Metric label="Uncertain Play operations" value={data.publishing.uncertain_operations + data.publishing.blocked_package_locks} detail="Need manual reconciliation" link={data.publishing.link} tone={data.publishing.uncertain_operations + data.publishing.blocked_package_locks ? 'danger' : 'neutral'} />
            <Metric label={`AI usage (${data.ai.month})`} value={`$${(data.ai.spent_usd + data.ai.reserved_usd).toFixed(2)}`} detail={`of $${data.ai.budget_usd.toFixed(2)} budget · ${data.ai.mode} mode · ${data.ai.generations_this_month} generation(s)`} link={data.ai.link} />
          </div>
          <div className="grid-2">
            <Card title="Worker health">
              <ul className="status-list">
                {data.workers.map(item => <li key={item.id}><span>{item.label}</span><StatusBadge state={item.state} /></li>)}
              </ul>
            </Card>
            <Card title="Browser and devices" actions={<a className="link" href={data.devices.link}>Environment</a>}>
              <ul className="status-list">
                <li><span>ADB</span><StatusBadge state={data.devices.adb_available ? 'configured' : 'not_configured'} label={data.devices.adb_available ? 'available' : 'unavailable'} /></li>
                <li><span>Devices online</span><span>{data.devices.devices.length}</span></li>
                <li><span>Playwright browser</span><StatusBadge state={data.browser.browser_binary_available ? 'configured' : 'not_configured'} label={data.browser.browser_binary_available ? 'installed' : 'not installed'} /></li>
                <li><span>Live Console mode</span><StatusBadge state={data.browser.live_enabled ? 'configured' : 'not_configured'} label={data.browser.live_enabled ? 'enabled' : 'disabled'} /></li>
                <li><span>Active browser sessions</span><span>{data.browser.active_sessions}</span></li>
              </ul>
            </Card>
          </div>
          <div className="grid-2">
            <Card title="Publishing readiness">
              <ul className="status-list">
                <li><span>Real Android build acceptance</span><StatusBadge state="pending" label={data.builds.real_android_acceptance} /></li>
                <li><span>Live Google Play publishing</span><StatusBadge state="pending" label={data.publishing.live_publishing_verified ? 'verified' : 'unverified'} /></li>
                <li><span>Blocked package locks</span><span>{data.publishing.blocked_package_locks}</span></li>
              </ul>
              {data.compliance.blockers.length > 0 && (
                <>
                  <h3>Compliance blockers</h3>
                  <ul className="status-list">
                    {data.compliance.blockers.map(item => (
                      <li key={item.application_id}><a href={`#/compliance?app=${item.application_id}`}>{item.application}</a><span>{item.missing} missing · <StatusBadge state={item.readiness} /></span></li>
                    ))}
                  </ul>
                </>
              )}
            </Card>
            <Card title="Recent activity" actions={<a className="link" href="#/activity">All activity</a>}>
              {data.recent_activity.length === 0 ? <p className="muted">No activity has been recorded yet.</p> : (
                <ol className="timeline compact">
                  {data.recent_activity.map(item => (
                    <li key={item.id} className={`severity-${item.severity}`}>
                      <time>{formatTime(item.at)}</time>
                      <span>{item.application ? <strong>{item.application}: </strong> : null}{item.summary}</span>
                    </li>
                  ))}
                </ol>
              )}
            </Card>
          </div>
        </>
      )}
    </>
  )
}
