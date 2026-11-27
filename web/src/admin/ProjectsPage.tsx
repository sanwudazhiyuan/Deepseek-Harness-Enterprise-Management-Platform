import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Checkbox,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  Tooltip,
  message,
} from 'antd'
import { useRef, useState } from 'react'
import { ApiError } from '../api/client'
import { ProjectKeysDrawer } from './ProjectKeysDrawer'
import { RuntimeDrawer } from './RuntimeDrawer'
import { adminApi, type AdminProject } from './api'

/** 409 codes whose detail belongs inline next to the grants controls. */
const INLINE_GRANT_CODES = new Set(['skill_deps_not_ready', 'requirements_conflict'])

interface ProjectForm {
  key: string
  name: string
  description?: string
  token_quota_monthly?: number | null
}

function EditModal({ project, onClose }: { project: AdminProject | null; onClose: () => void }) {
  const client = useQueryClient()
  const [form] = Form.useForm()
  const save = useMutation({
    mutationFn: (values: object) => adminApi.patchProject(project!.id, values),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'projects'] })
      message.success('项目已更新')
      onClose()
    },
    onError: (err: Error) => message.error(err.message),
  })
  return (
    <Modal
      title="编辑项目"
      open={project != null}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={save.isPending}
      destroyOnClose
    >
      <Form
        form={form}
        layout="vertical"
        onFinish={(values) => save.mutate(values)}
        initialValues={project ?? {}}
      >
        <Form.Item name="name" label="名称" rules={[{ required: true }]}>
          <Input />
        </Form.Item>
        <Form.Item name="description" label="描述">
          <Input.TextArea rows={3} />
        </Form.Item>
        <Form.Item name="status" label="状态">
          <Select
            options={[
              { value: 'active', label: 'active' },
              { value: 'archived', label: 'archived' },
            ]}
          />
        </Form.Item>
        <Form.Item name="queue_timeout_seconds" label="排队超时（秒）">
          <InputNumber min={30} max={7200} style={{ width: '100%' }} />
        </Form.Item>
      </Form>
    </Modal>
  )
}

function QuotaModal({ project, onClose }: { project: AdminProject | null; onClose: () => void }) {
  const client = useQueryClient()
  const [form] = Form.useForm<{ token_quota_monthly?: number | null }>()
  const save = useMutation({
    mutationFn: (values: { token_quota_monthly?: number | null }) =>
      adminApi.patchQuota(project!.id, values.token_quota_monthly ?? null),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'projects'] })
      message.success('配额已更新')
      onClose()
    },
    onError: (err: Error) => message.error(err.message),
  })
  return (
    <Modal
      title="调整配额"
      open={project != null}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={save.isPending}
      destroyOnClose
    >
      <Form
        form={form}
        layout="vertical"
        onFinish={(values) => save.mutate(values)}
        initialValues={{ token_quota_monthly: project?.token_quota_monthly }}
      >
        <Form.Item name="token_quota_monthly" label="月 Token 额度（留空为不限）">
          <InputNumber min={0} style={{ width: '100%' }} />
        </Form.Item>
      </Form>
    </Modal>
  )
}

function GrantsDrawer({
  project,
  onClose,
}: {
  project: AdminProject | null
  onClose: () => void
}) {
  const client = useQueryClient()
  const groups = useQuery({ queryKey: ['admin', 'groups'], queryFn: adminApi.groups })
  const skills = useQuery({ queryKey: ['admin', 'skills'], queryFn: adminApi.skills })
  const plugins = useQuery({ queryKey: ['admin', 'plugins'], queryFn: adminApi.plugins })
  const models = useQuery({ queryKey: ['admin', 'models'], queryFn: adminApi.models })
  const [groupIds, setGroupIds] = useState<string[]>([])
  const [weights, setWeights] = useState<Record<string, number>>({})
  const [skillIds, setSkillIds] = useState<string[]>([])
  const [pluginIds, setPluginIds] = useState<string[]>([])
  const [modelIds, setModelIds] = useState<string[]>([])
  const [loadedFor, setLoadedFor] = useState<string | null>(null)
  // Mirrors `loadedFor` for async callbacks: the single save request can fail
  // after the drawer has closed, when `project` is already null.
  const loadedForRef = useRef<string | null>(null)
  // Inline enable-gate detail (packages + sources), kept next to the controls
  // instead of a fleeting toast (§6.2).
  const [grantsError, setGrantsError] = useState<string | null>(null)
  // Seed the controls once per opened project (the drawer stays mounted).
  if (project != null && loadedFor !== project.id) {
    loadedForRef.current = project.id
    setLoadedFor(project.id)
    setGroupIds(project.groups.map((edge) => edge.group_id))
    setWeights(Object.fromEntries(project.groups.map((edge) => [edge.group_id, edge.weight])))
    setSkillIds(project.skills.filter((edge) => edge.enabled).map((edge) => edge.skill_id))
    setPluginIds(project.plugins.filter((edge) => edge.enabled).map((edge) => edge.plugin_id))
    setModelIds(project.models.filter((edge) => edge.enabled).map((edge) => edge.model_route_id))
    setGrantsError(null)
  }
  // Closing resets the seed marker as well as the inline error. A rejected
  // save commits nothing (the endpoint is atomic), so reopening the SAME
  // project re-seeds from the unchanged row rather than showing the attempted
  // values as if they had committed, and does not resurrect a stale 409.
  if (project == null && loadedFor !== null) {
    loadedForRef.current = null
    setLoadedFor(null)
    setGrantsError(null)
  }
  const save = useMutation({
    // The id rides in the mutation variables: the drawer can close while the
    // request is in flight, which sets `project` to null.
    mutationFn: ({ id }: { id: string }) =>
      adminApi.replaceGrants(id, {
        groups: groupIds.map((groupId) => ({ group_id: groupId, weight: weights[groupId] ?? 1 })),
        skills: skillIds.map((skillId) => ({ skill_id: skillId, enabled: true })),
        plugins: pluginIds.map((pluginId) => ({ plugin_id: pluginId, enabled: true })),
        models: modelIds.map((modelRouteId) => ({ model_route_id: modelRouteId, enabled: true })),
      }),
    onSuccess: (_result, vars) => {
      setGrantsError(null)
      void client.invalidateQueries({ queryKey: ['admin', 'projects'] })
      // Skill grants change the effective requirements the runtime drawer shows.
      void client.invalidateQueries({ queryKey: ['admin', 'project-runtime', vars.id] })
      message.success('授权已保存')
      onClose()
    },
    onError: (err: Error, vars: { id: string }) => {
      // The save is atomic, so a rejection left the row untouched; refresh
      // anyway so a catalog change that raced the save is reflected.
      void client.invalidateQueries({ queryKey: ['admin', 'projects'] })
      // The inline detail only reaches the user while the drawer is still open
      // on the project this save targeted. A 409 that lands after closing must
      // fall back to a toast, or the rejection would be silent.
      if (
        err instanceof ApiError &&
        INLINE_GRANT_CODES.has(err.code) &&
        loadedForRef.current === vars.id
      ) {
        // The server detail already names the packages and their sources.
        setGrantsError(err.message)
        return
      }
      message.error(err.message)
    },
  })
  return (
    <Drawer
      title={`授权 — ${project?.name ?? ''}`}
      open={project != null}
      onClose={onClose}
      width={480}
      extra={
        <Button
          type="primary"
          onClick={() => {
            if (project != null) save.mutate({ id: project.id })
          }}
          loading={save.isPending}
        >
          保存授权
        </Button>
      }
    >
      <Form layout="vertical">
        <Form.Item label="授权组（权重 1–10，决定排队份额）">
          <Select
            mode="multiple"
            value={groupIds}
            onChange={setGroupIds}
            options={(groups.data?.items ?? []).map((group) => ({
              value: group.id,
              label: group.name,
            }))}
          />
          {groupIds.map((groupId) => (
            <Space key={groupId} style={{ marginTop: 8 }}>
              <span>{groups.data?.items.find((group) => group.id === groupId)?.name ?? groupId}</span>
              <InputNumber
                min={1}
                max={10}
                value={weights[groupId] ?? 1}
                onChange={(value) => setWeights({ ...weights, [groupId]: value ?? 1 })}
              />
            </Space>
          ))}
        </Form.Item>
        <Form.Item label="技能">
          {grantsError != null && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 8 }}
              message={grantsError}
              data-testid="grants-error"
            />
          )}
          <Checkbox.Group
            value={skillIds}
            onChange={(values) => {
              setSkillIds(values as string[])
              setGrantsError(null)
            }}
            options={(skills.data?.items ?? []).map((skill) => {
              const enableable = skill.deps_state === 'none' || skill.deps_state === 'ready'
              // Already-enabled skills stay unchecked-able even when their
              // deps dropped back to pending: disabling is always allowed
              // (only NEW enables are gated server-side).
              const disabled = !enableable && !skillIds.includes(skill.id)
              const label = `${skill.name} (${skill.version})`
              return {
                value: skill.id,
                disabled,
                label: disabled ? (
                  <Tooltip title="依赖未就绪，无法启用；待依赖就绪后再授权">{label}</Tooltip>
                ) : (
                  label
                ),
              }
            })}
          />
        </Form.Item>
        <Form.Item label="插件">
          <Checkbox.Group
            value={pluginIds}
            onChange={(values) => setPluginIds(values as string[])}
            options={(plugins.data?.items ?? []).map((plugin) => {
              const enableable =
                plugin.status === 'active' && plugin.acquisition_state === 'ready'
              // Already-enabled plugins stay toggleable even when acquisition
              // dropped back to pending/error: disabling is always allowed and
              // only NEW enables are gated server-side (same rule as skills).
              const disabled = !enableable && !pluginIds.includes(plugin.id)
              const reason =
                plugin.status !== 'active'
                  ? '插件已停用，无法启用；请在插件目录中启用后再授权'
                  : '插件获取未就绪，无法启用；待获取就绪后再授权'
              return {
                value: plugin.id,
                disabled,
                label: disabled ? (
                  <Tooltip title={reason}>{plugin.display_name}</Tooltip>
                ) : (
                  plugin.display_name
                ),
              }
            })}
          />
        </Form.Item>
        <Form.Item label="模型">
          <Checkbox.Group
            value={modelIds}
            onChange={(values) => setModelIds(values as string[])}
            options={(models.data?.items ?? []).map((model) => ({
              value: model.id,
              label: model.display_name,
            }))}
          />
        </Form.Item>
      </Form>
    </Drawer>
  )
}

export function ProjectsPage() {
  const client = useQueryClient()
  const projects = useQuery({ queryKey: ['admin', 'projects'], queryFn: adminApi.projects })
  const [open, setOpen] = useState(false)
  const [editing, setEditing] = useState<AdminProject | null>(null)
  const [quotaFor, setQuotaFor] = useState<AdminProject | null>(null)
  const [grantsFor, setGrantsFor] = useState<AdminProject | null>(null)
  const [keysFor, setKeysFor] = useState<AdminProject | null>(null)
  const [runtimeFor, setRuntimeFor] = useState<AdminProject | null>(null)
  const [form] = Form.useForm<ProjectForm>()
  const create = useMutation({
    mutationFn: adminApi.createProject,
    onSuccess: () => {
      setOpen(false)
      form.resetFields()
      void client.invalidateQueries({ queryKey: ['admin', 'projects'] })
      message.success('项目已创建')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const purge = useMutation({
    mutationFn: adminApi.deleteProject,
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'projects'] })
      message.success('项目已删除')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const archive = useMutation({
    mutationFn: adminApi.archiveProject,
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'projects'] })
      message.success('项目已归档')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const columns = [
    { title: 'Key', dataIndex: 'key' },
    { title: '名称', dataIndex: 'name' },
    {
      title: '状态',
      dataIndex: 'status',
      render: (value: string) => <Tag>{value}</Tag>,
    },
    {
      title: '月额度',
      render: (_: unknown, row: AdminProject) =>
        row.token_quota_monthly?.toLocaleString() ?? '不限',
    },
    {
      title: '已用',
      render: (_: unknown, row: AdminProject) => row.quota.token_used.toLocaleString(),
    },
    { title: '授权组', render: (_: unknown, row: AdminProject) => row.groups.length },
    {
      title: '操作',
      render: (_: unknown, row: AdminProject) => (
        <Space>
          <Button size="small" onClick={() => setEditing(row)}>
            编辑
          </Button>
          <Button size="small" onClick={() => setGrantsFor(row)}>
            授权
          </Button>
          <Button size="small" onClick={() => setQuotaFor(row)}>
            配额
          </Button>
          <Button size="small" onClick={() => setKeysFor(row)}>
            外部接入
          </Button>
          <Button size="small" onClick={() => setRuntimeFor(row)}>
            运行时
          </Button>
          <Popconfirm
            title="删除该项目？"
            description="实例将被停止，会话、用量、授权一并删除，不可恢复。"
            okButtonProps={{ danger: true }}
            onConfirm={() => purge.mutate(row.id)}
          >
            <Button size="small" danger>
              删除
            </Button>
          </Popconfirm>
          <Popconfirm title="归档该项目？" onConfirm={() => archive.mutate(row.id)}>
            <Button size="small" danger>
              归档
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]
  return (
    <div>
      <Space className="page-toolbar">
        <Button type="primary" onClick={() => setOpen(true)}>
          创建项目
        </Button>
      </Space>
      <Table
        rowKey="id"
        columns={columns}
        dataSource={projects.data?.items ?? []}
        loading={projects.isLoading}
      />
      <Modal
        title="创建项目"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={create.isPending}
      >
        <Form form={form} layout="vertical" onFinish={(values) => create.mutate(values)}>
          <Form.Item
            name="key"
            label="Key"
            rules={[{ required: true, pattern: /^[a-z0-9][a-z0-9-]*$/ }]}
          >
            <Input />
          </Form.Item>
          <Form.Item name="name" label="名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={3} />
          </Form.Item>
          <Form.Item name="token_quota_monthly" label="月 Token 额度（留空为不限）">
            <InputNumber min={0} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>
      <EditModal project={editing} onClose={() => setEditing(null)} />
      <QuotaModal project={quotaFor} onClose={() => setQuotaFor(null)} />
      <GrantsDrawer project={grantsFor} onClose={() => setGrantsFor(null)} />
      <ProjectKeysDrawer project={keysFor} onClose={() => setKeysFor(null)} />
      <RuntimeDrawer project={runtimeFor} onClose={() => setRuntimeFor(null)} />
    </div>
  )
}
