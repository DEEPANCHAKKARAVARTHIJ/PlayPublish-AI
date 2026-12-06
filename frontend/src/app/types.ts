export type AppSummary = {
  id: string
  name: string
  simulated: boolean
  repository_url: string
  repository_validated: boolean
  package_name: string | null
  current_commit: string | null
  version_code: string | null
  version_name: string | null
  icon_asset_id: string | null
  analysis: { status: string }
  build: { status: string; variant: string | null; commit_sha: string | null }
  listing: { status: string; locale: string | null }
  assets: { approved: number; total: number }
  compliance: { status: string; missing: number | null }
  publishing: { connection: string; mode: string; manifest_id: string | null }
  release_readiness: string
  latest_workflow: { id: string; state: string; simulated: boolean } | null
  created_at: string
}

export type ActivityRecord = {
  id: string
  at: string | null
  category: string
  kind: string
  application_id: string | null
  application: string | null
  summary: string
  severity: 'info' | 'warning' | 'error'
  ref: { type: string; id: string } | null
  actor: string | null
}

export type ApprovalItem = {
  id?: string
  run_id?: string
  kind: string
  subject_kind?: string
  subject_id: string
  fingerprint?: string | null
  state: string
  summary: string
  resolution_path: string | null
  resolvable_here: boolean
  delegated: boolean
  details?: Record<string, unknown>
  requested_at?: string | null
  expires_at?: string | null
  source?: string
}
