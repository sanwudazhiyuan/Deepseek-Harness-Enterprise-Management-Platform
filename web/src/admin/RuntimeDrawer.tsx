import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Alert, Button, Drawer, Input, Space, Tag, Typography, message } from 'antd'
import { useRef, useState } from 'react'
import { adminApi, type AdminProject, type DepsState, type ProjectRuntime } from './api'

const DEPS_STATE_LABEL: Record<DepsState, string> = {
  none: '无依赖',
  pending: '解析中',
  ready: '就绪',
  error: '失败',
}

/**
 * Per-project runtime settings: the manual Python pins installed when an
 * instance starts, plus the read-only dependency picture (catalog §6.2) —
 * the enabled skills' breakdown, the computed effective union and a
 * wheelhouse-coverage hint. OS tooling comes from the shared runtime image
 * and is not editable here.
 */
export function RuntimeDrawer({
  project,
  onClose,
}: {
  project: AdminProject | null
  onClose: () => void
}) {
  const client = useQueryClient()
  const runtime = useQuery({
    queryKey: ['admin', 'project-runtime', project?.id],
    queryFn: () => adminApi.projectRuntime(project!.id),
    enabled: project != null,
  })
  const [loadedFor, setLoadedFor] = useState<string | null>(null)
  // Mirrors `loadedFor` for async callbacks: a save can resolve after the
  // drawer has closed, when `project` is already null.
  const loadedForRef = useRef<string | null>(null)
  const [value, setValue] = useState('')
  const [baseline, setBaseline] = useState('')
  const [saveError, setSaveError] = useState<string | null>(null)

  // Seed the editor once per opened project. The drawer stays mounted across
  // rows, so a guard is used instead of an effect dependency.
  if (project == null && loadedFor !== null) {
    loadedForRef.current = null
    setLoadedFor(null)
    setValue('')
    setBaseline('')
    setSaveError(null)
  }
  if (project != null && runtime.data !== undefined && loadedFor !== project.id) {
    loadedForRef.current = project.id
    setLoadedFor(project.id)
    setValue(runtime.data.python_requirements)
    setBaseline(runtime.data.python_requirements)
    setSaveError(null)
  }

  const save = useMutation({
    mutationFn: ({ id, text }: { id: string; text: string }) =>
      adminApi.replaceProjectRuntime(id, text),
    onSuccess: (result, vars) => {
      // Only the mutation variables may be read here: the drawer can close
      // while the PUT is in flight, which sets `project` to null. The cache
      // must always learn the server's normalised text, otherwise a reopen
      // re-seeds from the pre-edit snapshot. The PUT response carries only
      // the manual text, so merge it into the cached GET view to keep the
      // breakdown/effective/coverage sections until the invalidate refetch.
      client.setQueryData<ProjectRuntime>(['admin', 'project-runtime', vars.id], (old) =>
        old != null ? { ...old, python_requirements: result.python_requirements } : result,
      )
      void client.invalidateQueries({
        queryKey: ['admin', 'project-runtime', vars.id],
      })
      // Local state only belongs to this project while it is still loaded and
      // the user has not typed something newer in the meantime.
      if (loadedForRef.current === vars.id) {
        setValue(result.python_requirements)
        setBaseline(result.python_requirements)
        setSaveError(null)
      }
      message.success('运行时依赖已保存')
    },
    onError: (err: Error) => setSaveError(err.message),
  })

  const canSave = runtime.isSuccess && value !== baseline
  const breakdown = runtime.data?.skills ?? []
  const effective = runtime.data?.effective_requirements ?? ''
  const coverageWarnings = runtime.data?.coverage_warnings ?? []

  return (
    <Drawer
      title={`运行时 — ${project?.name ?? ''}`}
      open={project != null}
      onClose={onClose}
      width={640}
      extra={
        <Button
          type="primary"
          onClick={() => {
            if (project != null) save.mutate({ id: project.id, text: value })
          }}
          loading={save.isPending}
          disabled={!canSave || save.isPending}
        >
          保存
        </Button>
      }
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message="OS 工具（LibreOffice 等）来自共享运行时镜像，不按项目安装；此处仅管理 Python 依赖（每行 name==version）。"
      />
      {runtime.error != null && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          message={runtime.error.message}
          action={
            <Button
              size="small"
              onClick={() => void runtime.refetch()}
              loading={runtime.isFetching}
            >
              重试
            </Button>
          }
        />
      )}
      {saveError != null && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 16 }}
          message={saveError}
          data-testid="runtime-error"
        />
      )}
      <Typography.Paragraph type="secondary" style={{ marginBottom: 8 }}>
        实例启动时按此清单从离线 wheel 仓库安装；启用的技能还会带入它们自己的依赖。
      </Typography.Paragraph>
      <Input.TextArea
        aria-label="Python 依赖"
        value={value}
        onChange={(event) => {
          setValue(event.target.value)
          setSaveError(null)
        }}
        disabled={runtime.isLoading || runtime.isError || save.isPending}
        rows={8}
        spellCheck={false}
        style={{ fontFamily: 'monospace' }}
        placeholder={'# 每行一个精确版本，例如\nanthropic==0.40.0'}
      />
      {runtime.isSuccess && (
        <>
          <Typography.Title level={5} style={{ marginTop: 24 }}>
            技能依赖（只读）
          </Typography.Title>
          {breakdown.length === 0 ? (
            <Typography.Paragraph type="secondary">
              没有启用的技能带入依赖。
            </Typography.Paragraph>
          ) : (
            breakdown.map((skill) => (
              <div key={skill.name} style={{ marginBottom: 12 }}>
                <Space style={{ marginBottom: 4 }}>
                  <span>{skill.name}</span>
                  <Tag>{DEPS_STATE_LABEL[skill.deps_state]}</Tag>
                </Space>
                {skill.requirements !== '' && (
                  <pre
                    style={{
                      maxHeight: 120,
                      overflow: 'auto',
                      background: '#fafafa',
                      padding: 8,
                      margin: 0,
                      fontSize: 12,
                    }}
                  >
                    {skill.requirements}
                  </pre>
                )}
                {/* The note is driven by the contribution flag, not by whether
                    pins exist: a retried skill keeps its last-good pins stored
                    but contributes nothing until it resolves again. */}
                {!skill.contributes && (
                  <Typography.Paragraph type="secondary" style={{ margin: 0 }}>
                    {skill.deps_state === 'pending'
                      ? '依赖解析中，完成后带入锁定版本'
                      : skill.deps_state === 'error'
                        ? '依赖解析失败，暂不带入依赖'
                        : '无 Python 依赖'}
                  </Typography.Paragraph>
                )}
              </div>
            ))
          )}
          <Typography.Title level={5}>生效依赖（手动 ∪ 技能）</Typography.Title>
          <pre
            data-testid="runtime-effective"
            style={{
              maxHeight: 160,
              overflow: 'auto',
              background: '#fafafa',
              padding: 8,
              fontSize: 12,
            }}
          >
            {effective}
          </pre>
          {runtime.data?.conflicts != null && runtime.data.conflicts !== '' && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 16 }}
              message={runtime.data.conflicts}
              data-testid="runtime-conflicts"
            />
          )}
          {coverageWarnings.length > 0 ? (
            <Alert
              type="warning"
              showIcon
              message="以下生效依赖缺少兼容 wheel，实例启动将被阻止"
              description={
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {coverageWarnings.map((warning) => (
                    <li key={warning}>{warning}</li>
                  ))}
                </ul>
              }
              data-testid="runtime-coverage"
            />
          ) : (
            effective !== '' && (
              <Typography.Paragraph type="secondary" data-testid="runtime-coverage-ok">
                离线 wheel 仓库覆盖全部生效直接依赖（传递依赖与冲突以启动检查为准）。
              </Typography.Paragraph>
            )
          )}
        </>
      )}
    </Drawer>
  )
}
