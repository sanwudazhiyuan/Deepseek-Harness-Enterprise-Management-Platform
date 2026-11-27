import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { Alert, Button, Drawer, Progress, Spin, Steps, Typography } from 'antd'
import { useEffect, useRef, useState } from 'react'
import { ApiError } from '../api/client'
import { adminApi, type CatalogSkill, type SkillDepsProgress } from './api'

/** Catalog §6.2 stages: 解析 → 锁定版本 → 下载 wheel. */
const STEP_TITLES = ['解析', '锁定版本', '下载 wheel']
/** The backend already caps the log; mirror the bound for the render. */
const LOG_RENDER_LIMIT = 200

type StepStatus = 'wait' | 'process' | 'finish' | 'error'

/**
 * The failed step is derived from the last non-error stage tag in the log:
 * the error state itself carries stage "error", which loses the phase.
 */
function failedStep(log: string[]): number {
  for (let index = log.length - 1; index >= 0; index -= 1) {
    const match = /\[(resolve|download|ready)\]/.exec(log[index]!)
    if (match) return match[1] === 'download' ? 2 : 0
  }
  return 0
}

function stepStatuses(progress: SkillDepsProgress | undefined): StepStatus[] {
  if (progress?.state === 'ready') return ['finish', 'finish', 'finish']
  if (progress?.state === 'error') {
    const failed = failedStep(progress.log)
    return STEP_TITLES.map((_, index) =>
      index < failed ? 'finish' : index === failed ? 'error' : 'wait',
    )
  }
  // The resolve/download boundary completes 锁定版本; before the task picks
  // the row up (stage "") the first step is already in progress.
  if (progress?.stage === 'download') return ['finish', 'finish', 'process']
  return ['process', 'wait', 'wait']
}

/** Optimistic pending so polling resumes immediately after a retry. */
function resumePending(client: QueryClient, id: string) {
  client.setQueryData<SkillDepsProgress>(['admin', 'skill-deps', id], (old) =>
    old != null
      ? { ...old, state: 'pending', stage: '', percent: 0, error: null, wheel_count: null }
      : {
          state: 'pending',
          stage: '',
          percent: 0,
          log: [],
          error: null,
          wheel_count: null,
          requirements: '',
        },
  )
}

/**
 * Live dependency progress for one skill (catalog §6.1/§6.2): Steps/Progress
 * plus an auto-scrolling log, polled only while pending. `preview`/`warnings`
 * come from the upload response so the admin sees what was uploaded right
 * after submitting; opening the drawer from a row leaves them undefined.
 */
export function SkillDepsDrawer({
  skill,
  preview,
  warnings,
  onClose,
}: {
  skill: CatalogSkill | null
  preview?: string
  warnings?: string[]
  onClose: () => void
}) {
  const client = useQueryClient()
  const deps = useQuery({
    queryKey: ['admin', 'skill-deps', skill?.id],
    queryFn: () => adminApi.skillDeps(skill!.id),
    enabled: skill != null,
    // Poll ONLY while pending; ready/error/none are terminal (§6.2).
    refetchInterval: (query) => (query.state.data?.state === 'pending' ? 1500 : false),
  })
  const [retryError, setRetryError] = useState<string | null>(null)
  // Mirrors the loaded skill for async callbacks: a retry can resolve after
  // the drawer has closed or switched rows (same guard as RuntimeDrawer).
  const loadedForRef = useRef<string | null>(null)
  if (skill == null && loadedForRef.current !== null) {
    loadedForRef.current = null
    setRetryError(null)
  }
  if (skill != null && loadedForRef.current !== skill.id) {
    loadedForRef.current = skill.id
    setRetryError(null)
  }

  // A terminal transition refreshes the catalog rows: the deps_state badge
  // and the stored pins the ready view reads both live on the skill row.
  const state = deps.data?.state
  useEffect(() => {
    if (state === 'ready' || state === 'error' || state === 'none') {
      void client.invalidateQueries({ queryKey: ['admin', 'skills'] })
    }
  }, [state, client])

  const retry = useMutation({
    mutationFn: ({ id }: { id: string }) => adminApi.retrySkillDeps(id),
    onSuccess: (_result, vars) => {
      // Only the mutation variables may be read here: the drawer can close
      // while the POST is in flight, which sets `skill` to null.
      resumePending(client, vars.id)
      void client.invalidateQueries({ queryKey: ['admin', 'skills'] })
      if (loadedForRef.current === vars.id) setRetryError(null)
    },
    onError: (err: Error, vars) => {
      if (err instanceof ApiError && err.code === 'deps_pending') {
        // Another attempt is already in flight: adopt pending, no error UI.
        resumePending(client, vars.id)
        return
      }
      if (loadedForRef.current === vars.id) setRetryError(err.message)
    },
  })

  // Prefer the pins from the deps payload (same row read as the state): the
  // catalog row can lag one refetch behind a ready transition and flash empty.
  const readyPins = deps.data?.requirements ?? skill?.requirements ?? ''
  const logRef = useRef<HTMLPreElement>(null)
  const logText = (deps.data?.log ?? []).slice(-LOG_RENDER_LIMIT).join('\n')
  // Auto-scroll the log tail on every new line (§6.2).
  useEffect(() => {
    const element = logRef.current
    if (element) element.scrollTop = element.scrollHeight
  }, [logText])

  const statuses = stepStatuses(deps.data)
  const current = statuses.findIndex((status) => status !== 'finish')
  const progressStatus =
    state === 'error' ? 'exception' : state === 'ready' ? 'success' : 'active'

  return (
    <Drawer
      title={`依赖 — ${skill?.name ?? ''}`}
      open={skill != null}
      onClose={onClose}
      width={640}
    >
      {deps.error != null && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          message={deps.error.message}
          action={
            <Button
              size="small"
              onClick={() => void deps.refetch()}
              loading={deps.isFetching}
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
          data-testid="deps-retry-error"
        />
      )}
      {warnings != null && warnings.length > 0 && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message="离线 wheel 仓库缺少以下依赖，实例启动前需补齐 wheel"
          description={
            <ul style={{ margin: 0, paddingLeft: 18 }}>
              {warnings.map((warning) => (
                <li key={warning}>{warning}</li>
              ))}
            </ul>
          }
          data-testid="upload-warnings"
        />
      )}
      {deps.isLoading && (
        <Spin tip="正在加载依赖状态…">
          <div style={{ padding: 24 }} />
        </Spin>
      )}
      {state === 'none' && (
        <Alert type="info" showIcon message="该技能没有 Python 依赖" data-testid="deps-none" />
      )}
      {state != null && state !== 'none' && (
        <>
          <Steps
            size="small"
            current={current === -1 ? STEP_TITLES.length : current}
            items={STEP_TITLES.map((title, index) => ({ title, status: statuses[index] }))}
            style={{ marginBottom: 16 }}
          />
          <Progress
            percent={deps.data?.percent ?? 0}
            status={progressStatus}
            style={{ marginBottom: 16 }}
          />
          {state === 'error' && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 16 }}
              message={deps.data?.error ?? '依赖解析失败'}
              data-testid="deps-error"
              action={
                <Button
                  size="small"
                  danger
                  loading={retry.isPending}
                  onClick={() => {
                    if (skill != null) retry.mutate({ id: skill.id })
                  }}
                >
                  重试
                </Button>
              }
            />
          )}
          {state === 'pending' && preview != null && preview !== '' && (
            <>
              <Typography.Paragraph type="secondary" style={{ marginBottom: 4 }}>
                上传的 requirements（预览，解析完成后以锁定版本为准）
              </Typography.Paragraph>
              <pre
                data-testid="deps-preview"
                style={{
                  maxHeight: 160,
                  overflow: 'auto',
                  background: '#fafafa',
                  padding: 8,
                  marginBottom: 16,
                }}
              >
                {preview}
              </pre>
            </>
          )}
          {state === 'pending' && (preview == null || preview === '') && (
            <Typography.Paragraph type="secondary">
              解析完成后显示锁定的版本。
            </Typography.Paragraph>
          )}
          {state === 'ready' && (
            <>
              <Typography.Paragraph type="secondary" style={{ marginBottom: 4 }}>
                锁定版本（{readyPins.split('\n').filter(Boolean).length} 个直接依赖）
                · wheel 数量：
                <span data-testid="deps-wheel-count">{deps.data?.wheel_count ?? '未知'}</span>
              </Typography.Paragraph>
              <pre
                data-testid="deps-pins"
                style={{
                  maxHeight: 160,
                  overflow: 'auto',
                  background: '#fafafa',
                  padding: 8,
                  marginBottom: 16,
                }}
              >
                {readyPins}
              </pre>
            </>
          )}
          <Typography.Paragraph type="secondary" style={{ marginBottom: 4 }}>
            日志（最近 {LOG_RENDER_LIMIT} 行）
          </Typography.Paragraph>
          <pre
            ref={logRef}
            data-testid="deps-log"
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
