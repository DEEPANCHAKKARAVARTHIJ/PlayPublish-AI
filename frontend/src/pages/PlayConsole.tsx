import type { PageContext } from '../app/App'
import { BoundaryNote, NoApplication, Notice, PageHeader } from '../app/ui'
import PlayConsoleWorkspace from '../ui/PlayConsoleWorkspace'

export default function PlayConsole({ api, appId, app }: PageContext) {
  if (!appId) return <><PageHeader title="Play Console" /><NoApplication /></>
  return (
    <>
      <PageHeader title="Play Console" description="Visible, approval-bound browser assistance for Console flows the API cannot perform." />
      <BoundaryNote>Application creation, legal declarations, content ratings and review submission are never automated. Live mode needs backend enablement, manual Google sign-in, an observed account and a fresh approval for every plan.</BoundaryNote>
      {app?.simulated && <Notice tone="simulated">Simulated application: use mock or dry-run plans only.</Notice>}
      <div className="legacy"><PlayConsoleWorkspace applicationId={appId} packageName={app?.package_name ?? null} api={api} /></div>
    </>
  )
}
