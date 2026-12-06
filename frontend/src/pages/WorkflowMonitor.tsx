import { useMemo, useState } from 'react'
import { Download, GitBranch, RotateCcw, Square } from 'lucide-react'
import { downloadBlob, getJson, sendJson, useResource } from '../app/api'
import type { Api } from '../app/api'
import { Card, ErrorState, KeyValues, Loading, ModeBadge, Notice, Sha, StatusBadge, formatTime, humanize, toneFor } from '../app/ui'

export type Ref = { id: string; kind: string; ref_id: string; sha256: string | null; commit_sha: string | null; simulated: boolean; valid: boolean; invalidation_reason: string | null; details: Record<string, unknown> }
export type Execution = { attempt: number; outcome: string; worker_id: string; error_code: string | null; duration_ms: number | null; started_at?: string | null }
export type Step = {
  id: string; key: string; name: string; agent: string; agent_name: string; state: string; optional: boolean; depends_on: string[]
  attempt_count: number; max_attempts: number; waiting_reason: string | null; missing_inputs: string[]; error_code: string | null; error_message: string | null
  external: { kind: string; id: string } | null; outputs: Ref[]; service_jobs?: Ref[]; executions: Execution[]; invalidation_reason: string | null
  retryable: boolean; duration_ms?: number | null; next_attempt_at?: string | null; output_summary: Record<string, unknown> | null
}
export type RunApproval = { id: string; step_id: string; kind: string; subject_id: string; fingerprint: string | null; state: string; summary: string; resolution_path: string | null; resolvable_here: boolean; details: Record<string, unknown> }
export type RunDetail = {
  id: string; template_name: string; template_key: string; execution_mode: string; mode_description: string; simulated: boolean; state: string; progress: string
  commit_sha: string | null; cancel_requested: boolean; created_at: string
  readiness: { complete: boolean; pending_approvals: number; missing_inputs: { step: string; inputs: (string | null)[] }[]; live_eligibility_note: string; auto_publish: boolean } | null
  steps: Step[]; approvals: RunApproval[]; events: { id: string; type: string; message: string; created_at: string }[]
  costs: { operation: string; model: string; estimated_usd: number; reported_usd: number | null; state: string }[]
}

const ACTIVE = new Set(['queued', 'running', 'waiting_dependencies', 'waiting_developer_input', 'waiting_approval', 'blocked', 'unknown_external_outcome'])
const LIVE_STEP = new Set(['running', 'waiting_external', 'cancelling'])
const NODE_W = 168
const NODE_H = 54
const GAP_X = 52
const GAP_Y = 18

export function layout(steps: Step[]): { nodes: Map<string, { x: number; y: number; step: Step }>; width: number; height: number } {
  const depth = new Map<string, number>()
  const byKey = new Map(steps.map(step => [step.key, step]))
  const resolve = (key: string, seen = new Set<string>()): number => {
    if (depth.has(key)) return depth.get(key)!
    if (seen.has(key)) return 0
    seen.add(key)
    const step = byKey.get(key)
    const value = step && step.depends_on.length ? Math.max(...step.depends_on.map(dep => resolve(dep, seen))) + 1 : 0
    depth.set(key, value)
    return value
  }
  steps.forEach(step => resolve(step.key))
  const columns: Step[][] = []
  steps.forEach(step => { (columns[depth.get(step.key) ?? 0] ??= []).push(step) })
  const nodes = new Map<string, { x: number; y: number; step: Step }>()
  columns.forEach((column, columnIndex) => column.forEach((step, rowIndex) => {
    nodes.set(step.key, { x: 8 + columnIndex * (NODE_W + GAP_X), y: 8 + rowIndex * (NODE_H + GAP_Y), step })
  }))
  const rows = Math.max(1, ...columns.map(column => column.length))
  return { nodes, width: 16 + columns.length * (NODE_W + GAP_X) - GAP_X, height: 16 + rows * (NODE_H + GAP_Y) - GAP_Y }
}

function formatDuration(ms: number | null | undefined): string {
  if (!ms) return '—'
  return ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(1)} s`
}

export function DependencyGraph({ steps, selected, onSelect }: { steps: Step[]; selected?: string | null; onSelect: (key: string) => void }) {
  const { nodes, width, height } = useMemo(() => layout(steps), [steps])
  return (
    <div className="graph-scroll">
      <svg className="dag-svg" role="group" aria-label="Workflow dependency graph" width={width} height={height} viewBox={`0 0 ${width} ${height}`}>
        {[...nodes.values()].flatMap(({ step, x, y }) => step.depends_on.map(dep => {
          const from = nodes.get(dep)
          if (!from) return null
          const satisfied = ['completed', 'skipped'].includes(from.step.state)
          return <path key={`${dep}->${step.key}`} className={satisfied ? 'edge done' : 'edge'} d={`M${from.x + NODE_W},${from.y + NODE_H / 2} C${from.x + NODE_W + GAP_X / 2},${from.y + NODE_H / 2} ${x - GAP_X / 2},${y + NODE_H / 2} ${x},${y + NODE_H / 2}`} />
        }))}
        {[...nodes.values()].map(({ step, x, y }) => (
          <g key={step.key} transform={`translate(${x},${y})`} className={`node tone-${toneFor(step.state)}${LIVE_STEP.has(step.state) ? ' live' : ''}${selected === step.key ? ' selected' : ''}`}
            role="button" tabIndex={0} aria-label={`${step.name}: ${humanize(step.state)}`} aria-pressed={selected === step.key}
            onClick={() => onSelect(step.key)} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); onSelect(step.key) } }}>
            <rect width={NODE_W} height={NODE_H} rx={8} />
            <text x={10} y={20} className="node-title">{step.name.length > 24 ? `${step.name.slice(0, 23)}…` : step.name}</text>
            <text x={10} y={38} className="node-state">{humanize(step.state)}{step.attempt_count > 1 ? ` · try ${step.attempt_count}` : ''}</text>
          </g>
        ))}
      </svg>
    </div>
  )
}

export default function WorkflowMonitor({ api, applicationId, runId }: { api: Api; applicationId: string; runId: string }) {
  const base = `/applications/${applicationId}/orchestration/runs/${runId}`
  const run = useResource(() => getJson<RunDetail>(api, base), [api, base], 3000)
  const [selected, setSelected] = useState<string | null>(null)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const detail = run.data
  const step = detail?.steps.find(item => item.key === selected) ?? null

  async function control(path: string, success: string) {
    setBusy(true); setMessage('')
    try { await sendJson(api, `${base}/${path}`, 'POST'); setMessage(success); await run.reload() }
    catch (failure) { setMessage(failure instanceof Error ? failure.message : 'Request failed') }
    finally { setBusy(false) }
  }

  if (run.error && !detail) return <ErrorState message={run.error} onRetry={() => void run.reload()} />
  if (!detail) return <Loading label="Loading workflow" />
  const active = detail.steps.filter(item => LIVE_STEP.has(item.state))
  const invalidated = detail.steps.filter(item => item.invalidation_reason)
  return (
    <div className="stack">
      <Card title={detail.template_name} actions={<div className="row"><ModeBadge simulated={detail.simulated} mode={detail.execution_mode} /><StatusBadge state={detail.state} /></div>} label="Workflow run">
        <KeyValues items={[
          ['Run', <Sha value={detail.id} />], ['Source commit', <Sha value={detail.commit_sha} length={40} />],
          ['Progress', detail.progress], ['Started', formatTime(detail.created_at)],
          ['Active steps', active.length ? active.map(item => item.name).join(', ') : 'none'],
          ['Cancellation', detail.cancel_requested ? 'requested — waiting for underlying jobs' : 'not requested'],
        ]} />
        <p className="muted small">{detail.mode_description}</p>
        {detail.readiness && (
          <Notice tone={detail.readiness.complete ? (detail.simulated ? 'simulated' : 'success') : 'warning'}>
            {detail.readiness.complete
              ? (detail.simulated ? 'Simulation complete. Simulated outputs can never be published.' : 'Ready for release review in the Publishing workspace.')
              : `${detail.readiness.pending_approvals} approval(s) pending; ${detail.readiness.missing_inputs.length} step(s) waiting.`}{' '}
            {detail.readiness.live_eligibility_note}. Automatic publishing is off.
          </Notice>
        )}
        <div className="row wrap">
          <button type="button" className="btn" disabled={busy || !ACTIVE.has(detail.state) || detail.cancel_requested} onClick={() => void control('cancel', 'Cancellation requested; running jobs are stopped before resources are released.')}><Square size={13} aria-hidden /> Cancel run</button>
          <button type="button" className="btn" disabled={busy || detail.state === 'cancelled'} onClick={() => void control('refresh-source', 'Source re-resolved; a changed commit invalidates dependent outputs and approvals.')}><GitBranch size={13} aria-hidden /> Refresh source</button>
          <button type="button" className="btn" onClick={() => void downloadBlob(api, `${base}/export`, `workflow-${detail.id}.json`).catch(error => setMessage(String(error)))}><Download size={13} aria-hidden /> Export evidence</button>
        </div>
        {message && <Notice>{message}</Notice>}
      </Card>

      <Card title="Dependency graph" label="Dependency graph">
        <DependencyGraph steps={detail.steps} selected={selected} onSelect={setSelected} />
        <p className="muted small">Select a step to see its jobs, outputs, approvals and recovery state. Edges turn solid when the dependency is satisfied.</p>
      </Card>

      {step && (
        <Card title={step.name} label="Selected step" actions={<StatusBadge state={step.state} />}>
          <KeyValues items={[
            ['Agent', step.agent_name], ['Depends on', step.depends_on.join(', ') || 'none'],
            ['Attempts', `${step.attempt_count} of ${step.max_attempts}`], ['Duration', formatDuration(step.duration_ms)],
            ['Waiting for', step.waiting_reason], ['Error', step.error_code ? `${step.error_code}${step.error_message ? ` — ${step.error_message}` : ''}` : null],
            ['Recovery', step.invalidation_reason ? `Invalidated: ${step.invalidation_reason}` : step.next_attempt_at && step.state === 'queued' ? `Retry scheduled ${formatTime(step.next_attempt_at)}` : null],
          ]} />
          {step.missing_inputs.length > 0 && <><h3>Missing evidence and inputs</h3><ul className="missing">{step.missing_inputs.map(item => <li key={item}>{item}</li>)}</ul></>}
          <h3>Underlying service jobs</h3>
          {step.service_jobs?.length ? <ul className="refs">{step.service_jobs.map(ref => <li key={ref.id} className={ref.valid ? '' : 'invalid'}>{humanize(ref.kind)} <Sha value={ref.ref_id} />{ref.commit_sha ? <> at <Sha value={ref.commit_sha} /></> : null}{!ref.valid && <span className="muted"> — {ref.invalidation_reason}</span>}</li>)}</ul> : <p className="muted">No service job.</p>}
          <h3>Output artifacts</h3>
          {step.outputs.length ? <ul className="refs">{step.outputs.map(ref => <li key={ref.id} className={ref.valid ? '' : 'invalid'}>{ref.simulated && <span className="badge tone-simulated">Simulated</span>} {humanize(ref.kind)} <Sha value={ref.ref_id} />{ref.sha256 ? <> sha256 <Sha value={ref.sha256} /></> : null}{!ref.valid && <span className="muted"> — invalidated: {ref.invalidation_reason}</span>}</li>)}</ul> : <p className="muted">No outputs yet.</p>}
          <h3>Attempts</h3>
          {step.executions.length ? <table className="table"><thead><tr><th>#</th><th>Outcome</th><th>Worker</th><th>Duration</th><th>Error</th></tr></thead><tbody>{step.executions.map(item => <tr key={item.attempt}><td>{item.attempt}</td><td><StatusBadge state={item.outcome === 'retry_scheduled' ? 'pending' : item.outcome} label={humanize(item.outcome)} /></td><td><code>{item.worker_id}</code></td><td>{formatDuration(item.duration_ms)}</td><td>{item.error_code ?? '—'}</td></tr>)}</tbody></table> : <p className="muted">Not started.</p>}
          {step.retryable && <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void control(`steps/${step.key}/retry`, `${step.name} queued for retry.`)}><RotateCcw size={13} aria-hidden /> Retry {step.name}</button>}
          {step.state === 'unknown_external_outcome' && <Notice tone="danger">Unknown external outcome: never retried automatically. Reconcile in the Publishing or Play Console workspace.</Notice>}
        </Card>
      )}

      <Card title="Steps" label="Agents and steps">
        <table className="table">
          <thead><tr><th>Step</th><th>Agent</th><th>State</th><th>Attempts</th><th>Duration</th><th>Detail</th></tr></thead>
          <tbody>
            {detail.steps.map(item => (
              <tr key={item.key} className={LIVE_STEP.has(item.state) ? 'row-live' : ''}>
                <td><button type="button" className="link-button" onClick={() => setSelected(item.key)}>{item.name}</button>{item.optional && <span className="muted"> (optional)</span>}</td>
                <td>{item.agent_name}</td>
                <td><StatusBadge state={item.state} /></td>
                <td>{item.attempt_count}/{item.max_attempts}</td>
                <td>{formatDuration(item.duration_ms)}</td>
                <td className="detail-cell">{item.error_code ?? item.waiting_reason ?? (item.invalidation_reason ? `Invalidated: ${item.invalidation_reason}` : '')}{item.retryable && <> <button type="button" className="btn btn-ghost" disabled={busy} onClick={() => void control(`steps/${item.key}/retry`, `${item.name} queued for retry.`)}>Retry {item.name}</button></>}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {invalidated.length > 0 && <p className="muted small">{invalidated.length} step(s) were invalidated by upstream changes; their earlier outputs and approvals are kept as history.</p>}
      </Card>

      <div className="grid-2">
        <Card title="Approval requests">
          {detail.approvals.length === 0 ? <p className="muted">No approvals requested.</p> : (
            <ul className="status-list">{detail.approvals.map(item => <li key={item.id}><span>{humanize(item.kind)} — {item.summary}</span><StatusBadge state={item.state} /></li>)}</ul>
          )}
          <a className="link" href={`#/approvals?app=${applicationId}`}>Open the approval inbox</a>
        </Card>
        <Card title="Cost">
          {detail.costs.length === 0 ? <p className="muted">No paid operation in this run.</p> : (
            <ul className="status-list">{detail.costs.map(item => <li key={item.operation}><span>{item.model}: est. ${item.estimated_usd.toFixed(4)}{item.reported_usd != null ? ` · reported $${item.reported_usd.toFixed(4)}` : ''}</span><StatusBadge state={item.state} /></li>)}</ul>
          )}
        </Card>
      </div>

      <Card title="Event log">
        <ol className="timeline">{detail.events.slice(0, 60).map(item => <li key={item.id}><time>{formatTime(item.created_at)}</time><span>{item.message}</span></li>)}</ol>
      </Card>
    </div>
  )
}
