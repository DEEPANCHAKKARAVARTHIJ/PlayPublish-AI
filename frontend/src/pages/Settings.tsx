import { getJson, useResource } from '../app/api'
import type { PageContext } from '../app/App'
import { useTheme } from '../app/theme'
import type { ThemePreference } from '../app/theme'
import { Card, ErrorState, Loading, PageHeader, StatusBadge, humanize } from '../app/ui'

type Item = { id: string; label: string; state: string; detail: string; instructions: string; workers?: { id: string; label: string; state: string }[] }

export default function Settings({ api }: PageContext) {
  const readiness = useResource(() => getJson<{ items: Item[]; note: string }>(api, '/environment/readiness'), [api])
  const [theme, setTheme] = useTheme()
  return (
    <>
      <PageHeader title="Settings" description="Environment readiness and display preferences. Secret values and private key paths are never shown." />
      <Card title="Appearance">
        <fieldset className="radio-group"><legend>Theme</legend>
          {(['system', 'light', 'dark'] as ThemePreference[]).map(value => (
            <label key={value} className="radio"><input type="radio" name="theme" checked={theme === value} onChange={() => setTheme(value)} /> {value === 'system' ? 'Match system' : `${value[0].toUpperCase()}${value.slice(1)}`}</label>
          ))}
        </fieldset>
      </Card>
      <Card title="Environment readiness" actions={<button type="button" className="btn btn-ghost" onClick={() => void readiness.reload()}>Recheck</button>}>
        <p className="muted small">States: not configured → configured → tested (used successfully by this application) → independently verified (real external acceptance evidence). {readiness.data?.note}</p>
        {readiness.error && <ErrorState message={readiness.error} onRetry={() => void readiness.reload()} />}
        {readiness.loading && !readiness.data && <Loading label="Checking environment" />}
        {readiness.data && (
          <table className="table readiness-table">
            <thead><tr><th>Component</th><th>State</th><th>Status</th><th>How to configure</th></tr></thead>
            <tbody>
              {readiness.data.items.map(item => (
                <tr key={item.id}>
                  <td><strong>{item.label}</strong></td>
                  <td><StatusBadge state={item.state} label={humanize(item.state)} /></td>
                  <td>{item.detail}{item.workers && <ul className="inline-list">{item.workers.map(worker => <li key={worker.id}>{worker.label}: <StatusBadge state={worker.state} /></li>)}</ul>}</td>
                  <td className="muted small">{item.instructions}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </>
  )
}
