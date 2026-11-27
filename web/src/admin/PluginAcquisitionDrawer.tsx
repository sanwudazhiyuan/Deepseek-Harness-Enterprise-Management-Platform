import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Alert, Button, Drawer, Progress, Spin, Steps, Typography } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { adminApi, type CatalogPlugin, type PluginAcquisition } from './api'

// TODO(follow-up): this drawer duplicates ~100 lines of SkillDepsDrawer
// scaffolding (Steps/Progress/auto-scrolling log/polling/retry). Extract a
// shared progress drawer once both surfaces settle; kept separate in B5 to
// avoid a risky cross-feature refactor.

/** Catalog §6.2 stages: 下载 → 解包校验 → 探测兼容 → 就绪. */
const STEP_TITLES = ['下载', '解包校验', '探测兼容', '就绪']
const STAGE_INDEX: Record<string, number> = { fetch: 0, extract: 1, discover: 2, ready: 3 }
/** The backend already caps the log; mirror the bound for the render. */
const LOG_RENDER_LIMIT = 200

type StepStatus = 'wait' | 'process' | 'finish' | 'error'

/**
 * The failed step is derived from the last non-error stage tag in the log:
 * the error state itself carries stage "error", which loses the phase.
 */
function failedStep(log: string[]): number {
  for (let index = log.length - 1; index >= 0; index -= 1) {
    const match = /\[(fetch|extract|discover|ready)\]/.exec(log[index]!)
    if (match) return STAGE_INDEX[match[1]!] ?? 0
  }
  return 0
}

function stepStatuses(progress: PluginAcquisition | undefined): StepStatus[] {
  if (progress?.state === 'ready') return STEP_TITLES.map(() => 'finish')
  if (progress?.state === 'error') {
    const failed = failedStep(progress.log)
    return STEP_TITLES.map((_, index) =>
      index < failed ? 'finish' : index === failed ? 'error' : 'wait',
    )
  }
  // A retry's 202 can land while the stage still reads `error` (the task has
  // not stamped its first stage yet). That is "准备中", not a failed step:
  // keep the first one running.
  if (progress?.state === 'pending' && (progress.stage === 'error' || progress.stage === '')) {
    return ['process', 'wait', 'wait', 'wait']
  }
  // A pending row's stage is the phase currently running.
  const current = STAGE_INDEX[progress?.stage ?? ''] ?? 0
  return STEP_TITLES.map((_, index) =>
    index < current ? 'finish' : index === current ? 'process' : 'wait',
  )
}

/**
 * Live acquisition progress for one plugin (catalog §6.1/§6.2): Steps/Progress
 * plus an auto-scrolling log, polled only while pending. `elapsed_seconds`
 * comes from the response, never a client-side timer, so it survives the drawer
 * being closed and reopened.
 */
export function PluginAcquisitionDrawer({
  plugin,
  onClose,
}: {
  plugin: CatalogPlugin | null
  onClose: () => void
}) {
  const client = useQueryClient()
  const acquisition = useQuery({
    queryKey: ['admin', 'plugin-acquisition', plugin?.id],
    queryFn: () => adminApi.pluginAcquisition(plugin!.id),
    enabled: plugin != null,
    // Poll ONLY while pending; ready/error are terminal (§6.2).
    refetchInterval: (query) => (query.state.data?.state === 'pending' ? 1500 : false),
  })
  const [retryError, setRetryError] = useState<string | null>(null)
  // Mirrors the loaded plugin for async callbacks: a retry can resolve after
  // the drawer has closed or switched rows (same guard as SkillDepsDrawer).
  const loadedForRef = useRef<string | null>(null)
  if (plugin == null && loadedForRef.current !== null) {
    loadedForRef.current = null
    setRetryError(null)
  }
  if (plugin != null && loadedForRef.current !== plugin.id) {
    loadedForRef.current = plugin.id
    setRetryError(null)
  }

  // A terminal transition refreshes the catalog rows: the state tag, progress
  // bar and error detail all live on the plugin row.
  const state = acquisition.data?.state
  useEffect(() => {
    if (state === 'ready' || state === 'error') {
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
    }
  }, [state, client])

  const retry = useMutation({
    mutationFn: ({ id }: { id: string }) => adminApi.retryPlugin(id),
    onSuccess: (result, vars) => {
      // Seed from the returned 202 view: it already carries the new attempt's
      // stage/log/attempts, so the drawer does not flash the previous error
      // view for a poll interval. Only the mutation variables may be read
      // here: the drawer can close mid-flight, which sets `plugin` to null.
      client.setQueryData<PluginAcquisition>(
        ['admin', 'plugin-acquisition', vars.id],
        result,
      )
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
      if (loadedForRef.current === vars.id) setRetryError(null)
    },
    onError: (err: Error, vars) => {
      if (loadedForRef.current === vars.id) setRetryError(err.message)
    },
  })

  const progress = acquisition.data
  const serving = progress?.version ?? plugin?.version ?? ''
  const staged = progress?.pending_version ?? plugin?.pending_version ?? null
  const versionLabel = staged != null ? `${serving} → ${staged}` : serving

  const logRef = useRef<HTMLPreElement>(null)
  const logText = (progress?.log ?? []).slice(-LOG_RENDER_LIMIT).join('\n')
  // Auto-scroll the log tail on every new line (§6.2).
  useEffect(() => {
    const element = logRef.current
    if (element) element.scrollTop = element.scrollHeight
  }, [logText])

  const statuses = stepStatuses(progress)
  const current = statuses.findIndex((status) => status !== 'finish')
  const progressStatus =
    state === 'error' ? 'exception' : state === 'ready' ? 'success' : 'active'

  return (
    <Drawer
      title={`获取 — ${plugin?.package_name ?? ''} ${versionLabel}`.trimEnd()}
      open={plugin != null}
      onClose={onClose}
      width={640}
    >
      {acquisition.error != null && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          message={acquisition.error.message}
          action={
            <Button
              size="small"
              onClick={() => void acquisition.refetch()}
              loading={acquisition.isFetching}
            >
              重试
            </Button>
          }
        />
      )}
      {retryError != null && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          message={retryError}
          data-testid="acquisition-retry-error"
        />
      )}
      {acquisition.isLoading && (
        <Spin tip="正在加载获取状态…">
          <div style={{ padding: 24 }} />
        </Spin>
      )}
      {progress != null && (
        <>
          <Steps
            size="small"
            current={current === -1 ? STEP_TITLES.length : current}
            items={STEP_TITLES.map((title, index) => ({ title, status: statuses[index] }))}
            style={{ marginBottom: 16 }}
          />
          <Progress
            percent={progress.percent}
            status={progressStatus}
            style={{ marginBottom: 8 }}
          />
          {progress.elapsed_seconds != null && (
            <Typography.Paragraph
              type="secondary"
              style={{ marginBottom: 8 }}
              data-testid="acquisition-elapsed"
            >
              本次尝试耗时 {Math.round(progress.elapsed_seconds)} 秒 · 第 {progress.attempts} 次尝试
            </Typography.Paragraph>
          )}
          {progress.pending_version != null && progress.state === 'pending' && (
            <Alert
              type="info"
              showIcon
              style={{ marginBottom: 16 }}
              message={`正在获取 ${progress.pending_version}，当前 ${progress.version} 继续提供服务`}
              data-testid="acquisition-upgrade-note"
            />
          )}
          {state === 'error' && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 16 }}
              message={progress.error ?? '插件获取失败'}
              data-testid="acquisition-error"
              action={
                <Button
                  size="small"
                  danger
                  loading={retry.isPending}
                  onClick={() => {
                    if (plugin != null) {
                      retry.mutate({ id: plugin.id })
                    }
                  }}
                >
                  重试
                </Button>
              }
            />
          )}
          <Typography.Paragraph type="secondary" style={{ marginBottom: 4 }}>
            日志（最近 {LOG_RENDER_LIMIT} 行）
          </Typography.Paragraph>
          <pre
            ref={logRef}
            data-testid="acquisition-log"
            style={{
              maxHeight: 240,
              overflow: 'auto',
              background: '#fafafa',
              padding: 8,
              margin: 0,
              fontSize: 12,
            }}
          >
            {logText}
          </pre>
        </>
      )}
    </Drawer>
  )
}