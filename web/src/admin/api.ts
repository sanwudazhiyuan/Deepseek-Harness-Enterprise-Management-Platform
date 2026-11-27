import { api } from '../api/client'

export interface AdminUser {
  id: string
  username: string
  display_name: string
  role: 'admin' | 'user'
  status: 'active' | 'disabled'
  must_change_password: boolean
  max_active_turns: number | null
}

export interface AdminGroup {
  id: string
  name: string
  description: string
  max_active_turns: number | null
  member_ids: string[]
}

export interface AdminProject {
  id: string
  key: string
  name: string
  description: string
  status: 'active' | 'archived'
  token_quota_monthly: number | null
  quota: {
    token_limit: number | null
    token_used: number
    period_start: string
    reset_at: string
  }
  groups: { group_id: string; weight: number }[]
  skills: { skill_id: string; enabled: boolean }[]
  plugins: { plugin_id: string; enabled: boolean }[]
  models: { model_route_id: string; enabled: boolean }[]
}

export interface ProjectApiKey {
  id: string
  label: string
  key_prefix: string
  status: 'active' | 'revoked'
  created_by: string | null
  created_at: string
  revoked_at: string | null
  last_used_at: string | null
}

export interface RuntimeSkillBreakdown {
  name: string
  deps_state: DepsState
  requirements: string
  /** False while pending/error: stored pins are last-good, not effective. */
  contributes: boolean
}

/**
 * The GET carries the whole read-only dependency picture; the PUT response
 * only carries the normalised manual text, so the extra fields are optional.
 */
export interface ProjectRuntime {
  python_requirements: string
  skills?: RuntimeSkillBreakdown[]
  effective_requirements?: string
  coverage_warnings?: string[]
  conflicts?: string | null
}

export type DepsState = 'none' | 'pending' | 'ready' | 'error'

export interface CatalogSkill {
  id: string
  name: string
  description: string
  version: string
  status: string
  requirements: string
  deps_state: DepsState
}

/** Zip upload extras: the validated upload text and offline wheel warnings. */
export interface SkillUploadResult extends CatalogSkill {
  requirements_preview?: string
  warnings?: string[]
}

export interface SkillDepsProgress {
  state: DepsState
  stage: string
  percent: number
  log: string[]
  error: string | null
  wheel_count: number | null
  /**
   * Stored pins from the same row read as the state. Last-good pins survive a
   * retry, so this can be non-empty while `pending` (they do not contribute to
   * the effective set until the skill is `ready` again).
   */
  requirements: string
}

export type PluginSourceType = 'builtin' | 'registry' | 'upload'
export type PluginAcquisitionState = 'pending' | 'ready' | 'error'

export interface CatalogPlugin {
  id: string
  package_name: string
  display_name: string
  version: string
  description: string
  status: string
  // Acquisition fields (§5.1); a builtin row is always `ready` with no bundle.
  source_type: PluginSourceType
  registry_url: string | null
  storage_path: string | null
  bundle_entry: string | null
  checksum: string | null
  acquisition_state: PluginAcquisitionState
  acquisition_stage: string
  error_detail: string
  pending_version: string | null
  row_ids: string[]
}

/** The §6.1 progress contract for one plugin acquisition attempt. */
export interface PluginAcquisition {
  id: string
  source_type: PluginSourceType
  /** The version currently serving; `pending_version` is the staged upgrade. */
  version: string
  pending_version: string | null
  state: PluginAcquisitionState
  stage: string
  percent: number
  log: string[]
  error: string | null
  attempts: number
  started_at: string | null
  /** Only while `pending`; terminal rows report `null` (no growing wall clock). */
  elapsed_seconds: number | null
}

export interface CatalogModel {
  id: string
  key: string
  display_name: string
  protocol: string
  upstream_base_url: string
  upstream_model_id: string
  context_window: number
  max_output_tokens: number
  max_concurrency: number | null
  status: string
  /** Projects holding this route; they lose it when the route is deleted. */
  project_count: number
}

/** One ``.whl`` in the shared offline wheelhouse (``GET /api/admin/wheels``). */
export interface AdminWheel {
  filename: string
  package: string
  version: string
  size: number
  modified_at: string
  python_tag: string
  compatible: boolean
  /** Enabled skills whose stored requirements pin this exact name/version. */
  referenced_by: string[]
}

export type UsageGroupBy = 'model' | 'project'

export interface UsageReportFilters {
  from: string
  to: string
  projectIds: string[]
  modelKeys: string[]
  groupBy: UsageGroupBy
}

export interface UsageReportTotals {
  calls: number
  ok_calls: number
  failures: number
  quota_tokens: number
  input_tokens: number
  output_tokens: number
  cache_read_tokens: number
  cache_write_tokens: number
  avg_quota_tokens: number
}

export interface UsageReportRow {
  /** Filter token: model_key (route key) or str(project_id), by grouping. */
  key: string
  /** Human key shown in the table and CSV (route key / project key). */
  label: string
  name: string
  calls: number
  ok_calls: number
  failures: number
  quota_tokens: number
  input_tokens: number
  output_tokens: number
  share: number
}

export interface UsageReportSeries {
  key: string
  label: string
  name: string
  calls: number[]
  quota_tokens: number[]
}

export interface UsageReport {
  meta: {
    from: string
    to: string
    bucket: 'day' | 'hour'
    timezone: string
    group_by: UsageGroupBy
  }
  totals: UsageReportTotals
  buckets: string[]
  series: UsageReportSeries[]
  rows: UsageReportRow[]
}

/**
 * Query string for the usage report.
 *
 * Repeated `project_id`/`model_key` parameters narrow the result; an empty
 * array must send nothing at all, because the server reads an absent parameter
 * as "every value" and has no way to express "no values".
 */
export function usageReportQuery(filters: UsageReportFilters): URLSearchParams {
  const params = new URLSearchParams({
    from: filters.from,
    to: filters.to,
    group_by: filters.groupBy,
  })
  for (const id of filters.projectIds) params.append('project_id', id)
  for (const key of filters.modelKeys) params.append('model_key', key)
  return params
}

export const adminApi = {
  // A fresh password confirmation; sensitive user actions answer
  // 403 reauth_required until this succeeds.
  reauth: (password: string) =>
    api<void>('/api/auth/reauth', { method: 'POST', body: JSON.stringify({ password }) }),
  users: () => api<{ items: AdminUser[] }>('/api/admin/users'),
  createUser: (body: object) =>
    api<AdminUser>('/api/admin/users', { method: 'POST', body: JSON.stringify(body) }),
  patchUser: (id: string, body: object) =>
    api<AdminUser>(`/api/admin/users/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  // Hard delete: the server refuses with 409 user_in_use while history
  // references the row; disable/enable stays on patchUser.
  deleteUser: (id: string) => api<void>(`/api/admin/users/${id}`, { method: 'DELETE' }),
  resetPassword: (id: string, password: string) =>
    api<void>(`/api/admin/users/${id}/reset-password`, {
      method: 'POST',
      body: JSON.stringify({ password }),
    }),
  unlockUser: (id: string) => api<void>(`/api/admin/users/${id}/unlock`, { method: 'POST' }),
  groups: () => api<{ items: AdminGroup[] }>('/api/admin/groups'),
  createGroup: (body: object) =>
    api<AdminGroup>('/api/admin/groups', { method: 'POST', body: JSON.stringify(body) }),
  editGroup: (id: string, body: object) =>
    api<AdminGroup>(`/api/admin/groups/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteGroup: (id: string) => api<void>(`/api/admin/groups/${id}`, { method: 'DELETE' }),
  replaceMembers: (id: string, userIds: string[]) =>
    api<AdminGroup>(`/api/admin/groups/${id}/members`, {
      method: 'PUT',
      body: JSON.stringify({ user_ids: userIds }),
    }),
  projects: () => api<{ items: AdminProject[] }>('/api/admin/projects'),
  createProject: (body: object) =>
    api<AdminProject>('/api/admin/projects', { method: 'POST', body: JSON.stringify(body) }),
  patchProject: (id: string, body: object) =>
    api<AdminProject>(`/api/admin/projects/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  archiveProject: (id: string) =>
    api<void>(`/api/admin/projects/${id}/archive`, { method: 'POST' }),
  deleteProject: (id: string) =>
    api<void>(`/api/admin/projects/${id}`, { method: 'DELETE' }),
  patchQuota: (id: string, tokenQuotaMonthly: number | null) =>
    api<AdminProject>(`/api/admin/projects/${id}/quota`, {
      method: 'PATCH',
      body: JSON.stringify({ token_quota_monthly: tokenQuotaMonthly }),
    }),
  replaceGroups: (id: string, groups: { group_id: string; weight: number }[]) =>
    api<AdminProject>(`/api/admin/projects/${id}/groups`, {
      method: 'PUT',
      body: JSON.stringify({ groups }),
    }),
  replaceSkills: (id: string, skills: { skill_id: string; enabled: boolean }[]) =>
    api<AdminProject>(`/api/admin/projects/${id}/skills`, {
      method: 'PUT',
      body: JSON.stringify({ skills }),
    }),
  replacePlugins: (id: string, plugins: { plugin_id: string; enabled: boolean }[]) =>
    api<AdminProject>(`/api/admin/projects/${id}/plugins`, {
      method: 'PUT',
      body: JSON.stringify({ plugins }),
    }),
  replaceModels: (id: string, models: { model_route_id: string; enabled: boolean }[]) =>
    api<AdminProject>(`/api/admin/projects/${id}/models`, {
      method: 'PUT',
      body: JSON.stringify({ models }),
    }),
  // One atomic save: the four per-list PUTs above remain for other callers,
  // but the grants drawer must never leave a partial write behind.
  replaceGrants: (
    id: string,
    grants: {
      groups: { group_id: string; weight: number }[]
      skills: { skill_id: string; enabled: boolean }[]
      plugins: { plugin_id: string; enabled: boolean; config?: Record<string, unknown> }[]
      models: { model_route_id: string; enabled: boolean }[]
    },
  ) =>
    api<AdminProject>(`/api/admin/projects/${id}/grants`, {
      method: 'PUT',
      body: JSON.stringify(grants),
    }),
  projectApiKeys: (id: string) =>
    api<{ items: ProjectApiKey[] }>(`/api/admin/projects/${id}/api-keys`),
  // The plaintext is returned exactly once, by this call.
  createProjectApiKey: (id: string, label: string) =>
    api<{ key: string; item: ProjectApiKey }>(`/api/admin/projects/${id}/api-keys`, {
      method: 'POST',
      body: JSON.stringify({ label }),
    }),
  revokeProjectApiKey: (id: string, keyId: string) =>
    api<{ item: ProjectApiKey }>(`/api/admin/projects/${id}/api-keys/${keyId}/revoke`, {
      method: 'POST',
    }),
  projectRuntime: (id: string) =>
    api<ProjectRuntime>(`/api/admin/projects/${id}/runtime`),
  // The server validates and stores the normalised pins, so its response is
  // authoritative for the editor baseline.
  replaceProjectRuntime: (id: string, pythonRequirements: string) =>
    api<ProjectRuntime>(`/api/admin/projects/${id}/runtime`, {
      method: 'PUT',
      body: JSON.stringify({ python_requirements: pythonRequirements }),
    }),
  skills: () => api<{ items: CatalogSkill[] }>('/api/admin/skills'),
  uploadSkill: (form: FormData) =>
    api<SkillUploadResult>('/api/admin/skills', { method: 'POST', body: form }),
  patchSkill: (id: string, body: object) =>
    api<CatalogSkill>(`/api/admin/skills/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteSkill: (id: string) => api<void>(`/api/admin/skills/${id}`, { method: 'DELETE' }),
  skillDeps: (id: string) => api<SkillDepsProgress>(`/api/admin/skills/${id}/deps`),
  retrySkillDeps: (id: string) =>
    api<{ state: string }>(`/api/admin/skills/${id}/deps/retry`, { method: 'POST' }),
  plugins: () => api<{ items: CatalogPlugin[] }>('/api/admin/plugins'),
  createPlugin: (body: object) =>
    api<CatalogPlugin>('/api/admin/plugins', { method: 'POST', body: JSON.stringify(body) }),
  // `.tgz` upload (the offline route): identity comes from package.json.
  uploadPlugin: (form: FormData) =>
    api<CatalogPlugin>('/api/admin/plugins/upload', { method: 'POST', body: form }),
  pluginAcquisition: (id: string) =>
    api<PluginAcquisition>(`/api/admin/plugins/${id}/acquisition`),
  retryPlugin: (id: string) =>
    api<PluginAcquisition>(`/api/admin/plugins/${id}/retry`, { method: 'POST' }),
  patchPlugin: (id: string, body: object) =>
    api<CatalogPlugin>(`/api/admin/plugins/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deletePlugin: (id: string) => api<void>(`/api/admin/plugins/${id}`, { method: 'DELETE' }),
  models: () => api<{ items: CatalogModel[] }>('/api/admin/models'),
  createModel: (body: object) =>
    api<CatalogModel>('/api/admin/models', { method: 'POST', body: JSON.stringify(body) }),
  patchModel: (id: string, body: object) =>
    api<CatalogModel>(`/api/admin/models/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteModel: (id: string) => api<void>(`/api/admin/models/${id}`, { method: 'DELETE' }),
  wheels: () => api<{ items: AdminWheel[] }>('/api/admin/wheels'),
  // The existing upload endpoint takes a zip of already-built wheels; the tab
  // builds that archive from the selected .whl files.
  uploadWheels: (form: FormData) =>
    api<{ count: number; filenames: string[] }>('/api/admin/wheels/upload', {
      method: 'POST',
      body: form,
    }),
  deleteWheel: (filename: string) =>
    api<void>(`/api/admin/wheels/${encodeURIComponent(filename)}`, { method: 'DELETE' }),
  // Repeated parameters narrow the report; an empty array sends nothing, which
  // the server reads as "every project/model".
  usageReport: (filters: UsageReportFilters) =>
    api<UsageReport>(`/api/admin/usage/report?${usageReportQuery(filters).toString()}`),
}
export interface ConversationRow {
  id: string
  project: { id: string; key: string }
  user: { id: string; username: string }
  title: string
  started_at: string
  last_event_at: string
  message_count: number
  token_total: number
}

export interface TimelineRow {
  seq: number
  type: string
  role: string | null
  content: unknown
  tool_name: string | null
  ts: string | null
}

export interface AuditRow {
  id: number
  actor_id: string | null
  actor_type: string
  action: string
  target_type: string
  target_id: string
  detail: unknown
  ip: string
  created_at: string
}

export const conversationApi = {
  list: () => api<{ items: ConversationRow[] }>('/api/admin/conversations'),
  // A timeline read is audited: the reason is mandatory on the server too.
  timeline: (id: string, reason: string) =>
    api<{
      title: string
      project: { id: string; key: string }
      user: { id: string; username: string }
      timeline: TimelineRow[]
      view_recorded: boolean
    }>(
      `/api/admin/conversations/${id}?reason=${encodeURIComponent(reason)}`,
    ),
  downloadArchive: (id: string) => `/api/admin/conversations/${id}/archive`,
}

export const auditApi = {
  list: (action?: string) =>
    api<{ items: AuditRow[] }>(
      `/api/admin/audit${action ? `?action=${encodeURIComponent(action)}` : ''}`,
    ),
}
