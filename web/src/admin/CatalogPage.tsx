import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Card,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Progress,
  Radio,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  Upload,
  message,
  type UploadFile,
} from 'antd'
import type { RcFile } from 'antd/es/upload/interface'
import { useMemo, useState } from 'react'
import { ApiError } from '../api/client'
import { PluginAcquisitionDrawer } from './PluginAcquisitionDrawer'
import { SkillDepsDrawer } from './SkillDepsDrawer'
import {
  adminApi,
  type AdminWheel,
  type CatalogModel,
  type CatalogPlugin,
  type CatalogSkill,
  type DepsState,
  type PluginSourceType,
} from './api'
import { buildWheelsZip } from './wheelsZip'

const STORAGE_UNITS = ['B', 'KB', 'MB', 'GB', 'TB']

function formatBytes(size: number): string {
  let value = size
  let unit = 0
  while (value >= 1024 && unit < STORAGE_UNITS.length - 1) {
    value /= 1024
    unit += 1
  }
  return `${unit === 0 ? value : value.toFixed(1)} ${STORAGE_UNITS[unit]}`
}

const DEPS_STATE_META: Record<DepsState, { label: string; color: string }> = {
  none: { label: '无依赖', color: 'default' },
  pending: { label: '解析中', color: 'processing' },
  ready: { label: '就绪', color: 'success' },
  error: { label: '失败', color: 'error' },
}

const PLUGIN_SOURCE_LABEL: Record<PluginSourceType, string> = {
  builtin: '内置',
  registry: 'registry',
  upload: '本地',
}

/** Catalog §6.2 stage labels: 下载 → 解包校验 → 探测兼容 → 就绪. */
const ACQUISITION_STAGE_LABEL: Record<string, string> = {
  fetch: '下载',
  extract: '解包校验',
  discover: '探测兼容',
  ready: '就绪',
}

/**
 * A retry's 202 lands before the task's first transition, when the stage still
 * reads `error` (or `""`). That is "准备中", not a failure: the row is pending.
 */
function pendingStageLabel(stage: string): string {
  return ACQUISITION_STAGE_LABEL[stage] ?? '准备中'
}

/**
 * The list has no `percent` field, so the compact bar mirrors the backend's
 * stage-based percentage (`acquisition_percent`); the drawer shows the real one.
 */
const ACQUISITION_STAGE_PERCENT: Record<string, number> = {
  fetch: 10,
  extract: 40,
  discover: 70,
  ready: 100,
}

const PROTOCOLS = [
  { value: 'openai-chat', label: 'OpenAI Chat' },
  { value: 'anthropic-messages', label: 'Anthropic Messages' },
]

type ModelFormValues = {
  key: string
  display_name: string
  protocol: string
  upstream_base_url: string
  upstream_api_key?: string
  upstream_model_id: string
  context_window: number
  max_output_tokens: number
  max_concurrency?: number | null
}

function ModelModal({
  model,
  onClose,
}: {
  model: CatalogModel | null | undefined
  onClose: () => void
}) {
  const client = useQueryClient()
  const [form] = Form.useForm<ModelFormValues>()
  const editing = model != null
  const save = useMutation({
    mutationFn: (values: ModelFormValues) => {
      if (!editing) return adminApi.createModel(values)
      // key/protocol are immutable after creation; a blank key field means
      // "keep the stored secret", so it must not be sent as an empty rotation.
      const body: Record<string, unknown> = {
        display_name: values.display_name,
        upstream_base_url: values.upstream_base_url,
        upstream_model_id: values.upstream_model_id,
        context_window: values.context_window,
        max_output_tokens: values.max_output_tokens,
        max_concurrency: values.max_concurrency ?? null,
      }
      if (values.upstream_api_key) body.upstream_api_key = values.upstream_api_key
      return adminApi.patchModel(model.id, body)
    },
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'models'] })
      message.success(editing ? '模型已更新' : '模型已创建')
      onClose()
    },
    onError: (err: Error) => message.error(err.message),
  })
  return (
    <Modal
      title={editing ? '编辑模型' : '创建模型'}
      open={model !== undefined}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={save.isPending}
      destroyOnClose
    >
      <Form
        form={form}
        layout="vertical"
        onFinish={(values) => save.mutate(values)}
        initialValues={
          editing
            ? { ...model, upstream_api_key: '' }
            : { protocol: 'openai-chat', context_window: 32000, max_output_tokens: 1024 }
        }
      >
        <Form.Item
          name="key"
          label="Key"
          rules={[{ required: true, pattern: /^[a-z0-9][a-z0-9._-]*$/ }]}
        >
          <Input disabled={editing} />
        </Form.Item>
        <Form.Item name="display_name" label="名称" rules={[{ required: true }]}>
          <Input />
        </Form.Item>
        <Form.Item name="protocol" label="协议" rules={[{ required: true }]}>
          <Select options={PROTOCOLS} disabled={editing} />
        </Form.Item>
        <Form.Item name="upstream_base_url" label="上游 Base URL" rules={[{ required: true }]}>
          <Input placeholder="https://api.deepseek.com" />
        </Form.Item>
        <Form.Item
          name="upstream_api_key"
          label="上游 API Key"
          extra={editing ? '留空保持现有密钥不变' : undefined}
        >
          <Input.Password autoComplete="new-password" />
        </Form.Item>
        <Form.Item name="upstream_model_id" label="上游模型 ID" rules={[{ required: true }]}>
          <Input placeholder="deepseek-chat" />
        </Form.Item>
        <Form.Item name="context_window" label="上下文窗口" rules={[{ required: true }]}>
          <InputNumber min={1024} style={{ width: '100%' }} />
        </Form.Item>
        <Form.Item name="max_output_tokens" label="最大输出 Token" rules={[{ required: true }]}>
          <InputNumber min={1} style={{ width: '100%' }} />
        </Form.Item>
        <Form.Item name="max_concurrency" label="最大并发（留空不限）">
          <InputNumber min={1} style={{ width: '100%' }} />
        </Form.Item>
      </Form>
    </Modal>
  )
}

function ModelsTab() {
  const client = useQueryClient()
  const models = useQuery({ queryKey: ['admin', 'models'], queryFn: adminApi.models })
  // undefined = closed, null = create, row = edit.
  const [editing, setEditing] = useState<CatalogModel | null | undefined>(undefined)
  const [statusFilter, setStatusFilter] = useState<'all' | 'active' | 'disabled'>('all')
  const patch = useMutation({
    mutationFn: ({ id, status }: { id: string; status: string }) =>
      adminApi.patchModel(id, { status }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'models'] })
      message.success('模型状态已更新')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const remove = useMutation({
    mutationFn: (id: string) => adminApi.deleteModel(id),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'models'] })
      message.success('模型已删除')
    },
    onError: (err: Error) => {
      if (err instanceof ApiError && err.code === 'model_in_use') {
        const detail = err.detail ?? {}
        const usage = Number(detail.usage_records ?? 0)
        const projects =
          (detail.projects as Array<{ key: string; name: string }> | undefined) ?? []
        Modal.error({
          title: '无法删除模型',
          content: (
            <div>
              {projects.length > 0 ? (
                <>
                  <p>以下项目仍授权使用该模型，删除会移除其授权，因此被拒绝：</p>
                  <ul style={{ margin: '8px 0', paddingLeft: 20 }}>
                    {projects.map((project) => (
                      <li key={project.key}>
                        {project.key}（{project.name}）
                      </li>
                    ))}
                  </ul>
                </>
              ) : null}
              {usage > 0 ? (
                <p>{`该模型已有 ${usage} 条用量记录，不能删除。`}</p>
              ) : null}
              <p>请先取消相关授权，或改用“停用”。</p>
            </div>
          ),
        })
        return
      }
      message.error(err.message)
    },
  })
  const rows = models.data?.items ?? []
  const visibleRows =
    statusFilter === 'all' ? rows : rows.filter((row) => row.status === statusFilter)
  return (
    <div>
      <Space className="page-toolbar">
        <Button type="primary" onClick={() => setEditing(null)}>
          创建模型
        </Button>
        <Select
          value={statusFilter}
          onChange={setStatusFilter}
          style={{ width: 140 }}
          options={[
            { value: 'all', label: '全部状态' },
            { value: 'active', label: '启用' },
            { value: 'disabled', label: '停用' },
          ]}
        />
      </Space>
      <Table
        rowKey="id"
        loading={models.isLoading}
        dataSource={visibleRows}
        columns={[
          { title: 'Key', dataIndex: 'key' },
          { title: '名称', dataIndex: 'display_name' },
          { title: '协议', dataIndex: 'protocol' },
          { title: '上游', dataIndex: 'upstream_base_url' },
          {
            title: '状态',
            dataIndex: 'status',
            render: (value: string) => (
              <Tag color={value === 'active' ? 'success' : 'default'}>
                {value === 'active' ? '启用' : '停用'}
              </Tag>
            ),
          },
          {
            title: '操作',
            render: (_: unknown, row: CatalogModel) => (
              <Space>
                <Button size="small" onClick={() => setEditing(row)}>
                  编辑
                </Button>
                <Button
                  size="small"
                  onClick={() =>
                    patch.mutate({
                      id: row.id,
                      status: row.status === 'active' ? 'disabled' : 'active',
                    })
                  }
                >
                  {row.status === 'active' ? '停用' : '启用'}
                </Button>
                <Popconfirm
                  title="删除该模型？删除不可恢复。"
                  okText="确定"
                  okButtonProps={{ danger: true }}
                  onConfirm={() => remove.mutate(row.id)}
                >
                  <Button size="small" danger>
                    删除
                  </Button>
                </Popconfirm>
              </Space>
            ),
          },
        ]}
      />
      <ModelModal model={editing} onClose={() => setEditing(undefined)} />
    </div>
  )
}

function SkillsTab() {
  const client = useQueryClient()
  const skills = useQuery({ queryKey: ['admin', 'skills'], queryFn: adminApi.skills })
  const [open, setOpen] = useState(false)
  // The deps drawer target; preview/warnings ride along from the upload
  // response so the admin sees what was uploaded immediately (§6.2).
  const [depsFor, setDepsFor] = useState<{
    id: string
    preview?: string
    warnings?: string[]
  } | null>(null)
  const [statusFilter, setStatusFilter] = useState<'all' | 'active' | 'disabled'>('all')
  const [form] = Form.useForm<{ name?: string; version: string; file: UploadFile[] }>()
  const fileList = Form.useWatch('file', form)
  // A zip takes its name from the frontmatter; only a single SKILL.md needs
  // the form name (and must match the frontmatter).
  const isZip = (fileList?.[0]?.name ?? '').toLowerCase().endsWith('.zip')
  const upload = useMutation({
    mutationFn: (values: { name?: string; version: string; file: UploadFile[] }) => {
      const data = new FormData()
      data.append('name', values.name ?? '')
      data.append('version', values.version)
      // The form rule guarantees one selected file before submit; with
      // beforeUpload={() => false} the raw File lives on originFileObj.
      data.append('file', values.file[0]!.originFileObj!)
      return adminApi.uploadSkill(data)
    },
    onSuccess: (result) => {
      // The row appears immediately in pending; the refetch reconciles it
      // with the server's view (deps may already have progressed). Upsert by
      // id: a window-focus refetch may have delivered the committed row just
      // before this onSuccess, and a blind append would duplicate the rowKey.
      client.setQueryData<{ items: CatalogSkill[] }>(['admin', 'skills'], (old) =>
        old != null
          ? { ...old, items: [...old.items.filter((item) => item.id !== result.id), result] }
          : { items: [result] },
      )
      void client.invalidateQueries({ queryKey: ['admin', 'skills'] })
      message.success('技能已上传')
      setOpen(false)
      form.resetFields()
      setDepsFor({
        id: result.id,
        preview: result.requirements_preview,
        warnings: result.warnings,
      })
    },
    onError: (err: Error) => message.error(err.message),
  })
  const patch = useMutation({
    mutationFn: ({ id, status }: { id: string; status: string }) =>
      adminApi.patchSkill(id, { status }),
    onSuccess: (result) => {
      void client.invalidateQueries({ queryKey: ['admin', 'skills'] })
      message.success(result.status === 'active' ? '技能已启用' : '技能已停用')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const remove = useMutation({
    mutationFn: (id: string) => adminApi.deleteSkill(id),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'skills'] })
      message.success('技能已删除')
    },
    onError: (err: Error) => {
      if (err instanceof ApiError && err.code === 'skill_in_use') {
        const projects =
          (err.detail?.projects as Array<{ key: string; name: string }> | undefined) ?? []
        Modal.error({
          title: '无法删除技能',
          content: (
            <div>
              <p>以下项目仍授权使用该技能，删除会移除其授权，因此被拒绝：</p>
              {projects.length > 0 ? (
                <ul style={{ margin: '8px 0', paddingLeft: 20 }}>
                  {projects.map((project) => (
                    <li key={project.key}>
                      {project.key}（{project.name}）
                    </li>
                  ))}
                </ul>
              ) : null}
              <p>请先在这些项目中取消授权，或改用“停用”。</p>
            </div>
          ),
        })
        return
      }
      message.error(err.message)
    },
  })
  const rows = skills.data?.items ?? []
  const visibleRows =
    statusFilter === 'all' ? rows : rows.filter((row) => row.status === statusFilter)
  return (
    <div>
      <Space className="page-toolbar">
        <Button type="primary" onClick={() => setOpen(true)}>
          上传技能
        </Button>
        <Select
          value={statusFilter}
          onChange={setStatusFilter}
          style={{ width: 140 }}
          options={[
            { value: 'all', label: '全部状态' },
            { value: 'active', label: '启用' },
            { value: 'disabled', label: '停用' },
          ]}
        />
      </Space>
      <Table
        rowKey="id"
        loading={skills.isLoading}
        dataSource={visibleRows}
        columns={[
          { title: '名称', dataIndex: 'name' },
          { title: '版本', dataIndex: 'version' },
          { title: '描述', dataIndex: 'description' },
          {
            title: '状态',
            dataIndex: 'status',
            render: (value: string) => (
              <Tag color={value === 'active' ? 'success' : 'default'}>
                {value === 'active' ? '启用' : '停用'}
              </Tag>
            ),
          },
          {
            title: '依赖',
            dataIndex: 'deps_state',
            render: (value: DepsState) => (
              <Tag color={DEPS_STATE_META[value].color}>{DEPS_STATE_META[value].label}</Tag>
            ),
          },
          {
            title: '操作',
            render: (_: unknown, row: CatalogSkill) => (
              <Space>
                <Button size="small" onClick={() => setDepsFor({ id: row.id })}>
                  详情
                </Button>
                <Button
                  size="small"
                  onClick={() =>
                    patch.mutate({
                      id: row.id,
                      status: row.status === 'active' ? 'disabled' : 'active',
                    })
                  }
                >
                  {row.status === 'active' ? '停用' : '启用'}
                </Button>
                <Popconfirm
                  title="删除该技能？删除不可恢复。"
                  okText="确定"
                  okButtonProps={{ danger: true }}
                  onConfirm={() => remove.mutate(row.id)}
                >
                  <Button size="small" danger>
                    删除
                  </Button>
                </Popconfirm>
              </Space>
            ),
          },
        ]}
      />
      <Modal
        title="上传技能"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={upload.isPending}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" onFinish={(values) => upload.mutate(values)}>
          <Form.Item
            name="name"
            label="名称（须与 frontmatter 一致）"
            extra={isZip ? 'zip 上传时名称取自 frontmatter，可留空' : undefined}
            rules={[{ required: !isZip, message: '请填写名称' }]}
          >
            <Input />
          </Form.Item>
          <Form.Item name="version" label="版本" rules={[{ required: true }]}>
            <Input placeholder="1.0.0" />
          </Form.Item>
          <Form.Item
            name="file"
            label="技能包"
            valuePropName="fileList"
            getValueFromEvent={(e) => (Array.isArray(e) ? e : e?.fileList)}
            rules={[{ required: true, message: '请选择文件' }]}
          >
            <Upload.Dragger beforeUpload={() => false} maxCount={1} accept=".zip,.md,.markdown">
              <p style={{ margin: '8px 0' }}>点击或拖拽文件到此区域上传</p>
              <p style={{ margin: 0, fontSize: 12, color: '#888888' }}>
                支持 .zip 技能包（压缩后 ≤ 50 MB，须含 SKILL.md，可选 requirements.txt）或单个
                SKILL.md（≤ 2 MB）
              </p>
            </Upload.Dragger>
          </Form.Item>
        </Form>
      </Modal>
      <SkillDepsDrawer
        skill={skills.data?.items.find((item) => item.id === depsFor?.id) ?? null}
        preview={depsFor?.preview}
        warnings={depsFor?.warnings}
        onClose={() => setDepsFor(null)}
      />
    </div>
  )
}

type PluginEditValues = {
  display_name: string
  description?: string
  status: string
}

function EditPluginModal({
  plugin,
  onClose,
}: {
  plugin: CatalogPlugin | null
  onClose: () => void
}) {
  const client = useQueryClient()
  const [form] = Form.useForm<PluginEditValues>()
  const save = useMutation({
    mutationFn: (values: PluginEditValues) =>
      adminApi.patchPlugin(plugin!.id, {
        display_name: values.display_name,
        description: values.description ?? '',
        status: values.status,
      }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
      message.success('插件已更新')
      onClose()
    },
    onError: (err: Error) => message.error(err.message),
  })
  return (
    <Modal
      title="编辑插件"
      open={plugin != null}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={save.isPending}
      destroyOnHidden
    >
      <Form
        form={form}
        layout="vertical"
        onFinish={(values) => save.mutate(values)}
        initialValues={
          plugin != null
            ? {
                display_name: plugin.display_name,
                description: plugin.description,
                status: plugin.status,
              }
            : {}
        }
      >
        <Form.Item name="display_name" label="显示名" rules={[{ required: true }]}>
          <Input />
        </Form.Item>
        <Form.Item name="description" label="描述">
          <Input.TextArea rows={3} />
        </Form.Item>
        <Form.Item name="status" label="状态">
          <Select
            options={[
              { value: 'active', label: 'active' },
              { value: 'disabled', label: 'disabled' },
            ]}
          />
        </Form.Item>
      </Form>
    </Modal>
  )
}

function UpgradePluginModal({
  plugin,
  onClose,
  onStarted,
}: {
  plugin: CatalogPlugin | null
  onClose: () => void
  onStarted: (id: string) => void
}) {
  const client = useQueryClient()
  const [form] = Form.useForm<{ version: string }>()
  const upgrade = useMutation({
    // The id rides in the mutation variables: the modal can close while the
    // PATCH is in flight, which sets `plugin` to null.
    mutationFn: (values: { id: string; version: string }) =>
      adminApi.patchPlugin(values.id, { version: values.version }),
    onSuccess: (_result, values) => {
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
      message.success('升级已开始')
      onClose()
      onStarted(values.id)
    },
    onError: (err: Error) => message.error(err.message),
  })
  return (
    <Modal
      title={`升级插件 — ${plugin?.package_name ?? ''}`}
      open={plugin != null}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={upgrade.isPending}
      destroyOnHidden
    >
      <Form form={form} layout="vertical" onFinish={(values) => {
        if (plugin != null) upgrade.mutate({ id: plugin.id, version: values.version })
      }}>
        <Form.Item
          name="version"
          label={`新版本（当前 ${plugin?.version ?? ''}）`}
          rules={[{ required: true, message: '请填写新版本' }]}
        >
          <Input placeholder="2.0.0" />
        </Form.Item>
      </Form>
    </Modal>
  )
}

type PluginFormValues = {
  source_type: PluginSourceType
  package_name?: string
  display_name?: string
  version?: string
  description?: string
  registry_url?: string
  registry_token?: string
  file?: UploadFile[]
}

// TODO(follow-up): CatalogPage.tsx is now ~860 lines across four tabs. Split
// each tab (and its modals) into its own module once the M6 UI settles.
function PluginsTab() {
  const client = useQueryClient()
  const plugins = useQuery({
    queryKey: ['admin', 'plugins'],
    queryFn: adminApi.plugins,
    // §6.2: the LIST itself must advance while any row is acquiring, so a
    // closed drawer (or a page opened on an earlier session's pending row)
    // still reaches the terminal state. Stops as soon as none is pending.
    refetchInterval: (query) =>
      query.state.data?.items.some((item) => item.acquisition_state === 'pending')
        ? 1500
        : false,
  })
  const [open, setOpen] = useState(false)
  const [statusFilter, setStatusFilter] = useState<'all' | 'active' | 'disabled'>('all')
  const [editing, setEditing] = useState<CatalogPlugin | null>(null)
  const [upgrading, setUpgrading] = useState<CatalogPlugin | null>(null)
  // The acquisition drawer target (a plugin id). The drawer reads live progress
  // from its own endpoint and finds the row in the list for the title.
  const [acquisitionFor, setAcquisitionFor] = useState<string | null>(null)
  const [form] = Form.useForm<PluginFormValues>()
  const sourceType = Form.useWatch('source_type', form) ?? 'registry'

  const register = useMutation({
    mutationFn: (values: PluginFormValues) => {
      if (values.source_type === 'upload') {
        const data = new FormData()
        // The form rule guarantees one selected file before submit; with
        // beforeUpload={() => false} the raw File lives on originFileObj.
        data.append('file', values.file![0]!.originFileObj!)
        if (values.version) data.append('version', values.version)
        if (values.display_name) data.append('display_name', values.display_name)
        if (values.description) data.append('description', values.description)
        return adminApi.uploadPlugin(data)
      }
      const body: Record<string, unknown> = {
        package_name: values.package_name,
        display_name: values.display_name,
        version: values.version,
        description: values.description ?? '',
        source_type: values.source_type,
      }
      if (values.source_type === 'registry') {
        if (values.registry_url) body.registry_url = values.registry_url
        if (values.registry_token) body.registry_token = values.registry_token
      }
      return adminApi.createPlugin(body)
    },
    onSuccess: (result, values) => {
      // The row appears immediately in pending; the refetch reconciles it with
      // the server's view. Upsert by id (same duplicate-window guard as skills).
      client.setQueryData<{ items: CatalogPlugin[] }>(['admin', 'plugins'], (old) =>
        old != null
          ? { ...old, items: [...old.items.filter((item) => item.id !== result.id), result] }
          : { items: [result] },
      )
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
      message.success(
        values.source_type === 'builtin' ? '插件已注册' : '插件获取已开始',
      )
      setOpen(false)
      form.resetFields()
      // Registry/upload return 202 with a pending row: open its live progress
      // drawer right away, while it acquires.
      if (values.source_type !== 'builtin') setAcquisitionFor(result.id)
    },
    onError: (err: Error) => message.error(err.message),
  })
  const remove = useMutation({
    mutationFn: adminApi.deletePlugin,
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
      message.success('插件已删除')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const cancelUpgrade = useMutation({
    mutationFn: (id: string) => adminApi.patchPlugin(id, { cancel_upgrade: true }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
      message.success('已取消升级')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const retry = useMutation({
    mutationFn: adminApi.retryPlugin,
    onSuccess: (result) => {
      // Seed the drawer with the 202 view and open it so the retry is visible.
      client.setQueryData(['admin', 'plugin-acquisition', result.id], result)
      void client.invalidateQueries({ queryKey: ['admin', 'plugins'] })
      setAcquisitionFor(result.id)
    },
    onError: (err: Error) => message.error(err.message),
  })

  const rows = plugins.data?.items ?? []
  const visibleRows =
    statusFilter === 'all' ? rows : rows.filter((row) => row.status === statusFilter)
  return (
    <div>
      <Space className="page-toolbar">
        <Button type="primary" onClick={() => setOpen(true)}>
          注册插件
        </Button>
        <Select
          value={statusFilter}
          onChange={setStatusFilter}
          style={{ width: 140 }}
          options={[
            { value: 'all', label: '全部状态' },
            { value: 'active', label: '启用' },
            { value: 'disabled', label: '停用' },
          ]}
        />
      </Space>
      <Table
        rowKey="id"
        loading={plugins.isLoading}
        dataSource={visibleRows}
        onRow={(row) => ({ onClick: () => setAcquisitionFor(row.id) })}
        columns={[
          { title: '包名', dataIndex: 'package_name' },
          { title: '显示名', dataIndex: 'display_name' },
          {
            title: '来源',
            render: (_: unknown, row: CatalogPlugin) => (
              <Tag>{PLUGIN_SOURCE_LABEL[row.source_type]}</Tag>
            ),
          },
          {
            title: '版本',
            render: (_: unknown, row: CatalogPlugin) =>
              row.pending_version != null ? (
                <span>
                  {row.version} → <b>{row.pending_version}</b>
                </span>
              ) : (
                row.version
              ),
          },
          {
            title: '状态',
            dataIndex: 'status',
            render: (value: string) => (
              <Tag color={value === 'active' ? 'success' : 'default'}>
                {value === 'active' ? '启用' : '停用'}
              </Tag>
            ),
          },
          {
            title: '获取状态',
            render: (_: unknown, row: CatalogPlugin) => {
              const pending = row.acquisition_state === 'pending'
              const label = pending
                ? pendingStageLabel(row.acquisition_stage)
                : row.acquisition_state === 'error'
                  ? '失败'
                  : '就绪'
              return (
                <Space direction="vertical" size={2} style={{ maxWidth: 200 }}>
                  <Tag
                    color={
                      pending ? 'processing' : row.acquisition_state === 'error' ? 'error' : 'success'
                    }
                  >
                    {label}
                  </Tag>
                  {pending && (
                    <Progress
                      percent={ACQUISITION_STAGE_PERCENT[row.acquisition_stage] ?? 0}
                      size="small"
                      showInfo={false}
                      status="active"
                      style={{ width: 100, margin: 0 }}
                    />
                  )}
                  {row.acquisition_state === 'error' && row.error_detail !== '' && (
                    <Tooltip title={row.error_detail}>
                      <Typography.Text
                        type="danger"
                        ellipsis
                        style={{ maxWidth: 180, fontSize: 12 }}
                        data-testid={`plugin-error-${row.id}`}
                      >
                        {row.error_detail}
                      </Typography.Text>
                    </Tooltip>
                  )}
                </Space>
              )
            },
          },
          {
            title: '操作',
            render: (_: unknown, row: CatalogPlugin) => {
              // Capability narrowing (recorded, accepted): the backend would accept a
              // re-target while a row is mid-upgrade (`ready` + pending_version),
              // but this UI disables 升级 then; the admin must 取消升级 first.
              const upgradable =
                row.source_type === 'registry' && row.acquisition_state === 'ready'
              const upgradeReason =
                row.source_type === 'upload'
                  ? '本地 tgz 插件不支持在线升级，请删除后重新上传新版本'
                  : row.source_type === 'builtin'
                    ? '内置插件随镜像发布，不能在线升级'
                    : '插件获取未就绪，就绪后才能升级'
              const upgradeButton = (
                <Button
                  size="small"
                  disabled={!upgradable}
                  onClick={() => setUpgrading(row)}
                >
                  升级
                </Button>
              )
              return (
                <Space onClick={(event) => event.stopPropagation()}>
                  <Button size="small" onClick={() => setAcquisitionFor(row.id)}>
                    进度
                  </Button>
                  <Button size="small" onClick={() => setEditing(row)}>
                    编辑
                  </Button>
                  {upgradable ? (
                    upgradeButton
                  ) : (
                    <Tooltip title={upgradeReason}>
                      <span>{upgradeButton}</span>
                    </Tooltip>
                  )}
                  {row.pending_version != null && (
                    <Button
                      size="small"
                      onClick={() => cancelUpgrade.mutate(row.id)}
                      loading={cancelUpgrade.isPending}
                    >
                      取消升级
                    </Button>
                  )}
                  {row.acquisition_state === 'error' && (
                    <Button size="small" onClick={() => retry.mutate(row.id)}>
                      重试
                    </Button>
                  )}
                  <Popconfirm
                    title="删除该插件？"
                    onConfirm={() => remove.mutate(row.id)}
                    disabled={row.source_type === 'builtin'}
                  >
                    <Button size="small" danger disabled={row.source_type === 'builtin'}>
                      删除
                    </Button>
                  </Popconfirm>
                </Space>
              )
            },
          },
        ]}
      />
      <Modal
        title="注册插件"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={register.isPending}
        destroyOnHidden
      >
        <Form
          form={form}
          layout="vertical"
          onFinish={(values) => register.mutate(values)}
          initialValues={{ source_type: 'registry' }}
        >
          <Form.Item name="source_type" label="来源">
            <Radio.Group
              options={[
                { value: 'registry', label: 'npm registry' },
                { value: 'upload', label: '本地 tgz' },
                { value: 'builtin', label: '内置' },
              ]}
            />
          </Form.Item>
          {sourceType === 'upload' ? (
            <>
              <Form.Item
                name="file"
                label="插件包（.tgz）"
                valuePropName="fileList"
                getValueFromEvent={(e) => (Array.isArray(e) ? e : e?.fileList)}
                rules={[{ required: true, message: '请选择 .tgz 文件' }]}
                extra="包名与版本取自 package.json；版本留空时以包内 manifest 为准"
              >
                <Upload beforeUpload={() => false} maxCount={1} accept=".tgz">
                  <Button>选择 .tgz 文件</Button>
                </Upload>
              </Form.Item>
              <Form.Item name="version" label="版本（可选，须与包内一致）">
                <Input placeholder="0.2.2-rc.1" />
              </Form.Item>
              <Form.Item name="display_name" label="显示名（可选）">
                <Input />
              </Form.Item>
            </>
          ) : (
            <>
              <Form.Item name="package_name" label="包名" rules={[{ required: true }]}>
                <Input placeholder="@deepseek-ai/dsh-skill-filesystem" />
              </Form.Item>
              <Form.Item name="display_name" label="显示名" rules={[{ required: true }]}>
                <Input />
              </Form.Item>
              <Form.Item name="version" label="版本" rules={[{ required: true }]}>
                <Input placeholder="0.2.2-rc.1" />
              </Form.Item>
              {sourceType === 'registry' && (
                <>
                  <Form.Item
                    name="registry_url"
                    label="Registry URL（可选）"
                    extra="留空使用平台默认 npm 镜像"
                  >
                    <Input placeholder="https://registry.npmmirror.com" />
                  </Form.Item>
                  <Form.Item name="registry_token" label="Registry Token（可选，私有源）">
                    <Input.Password autoComplete="new-password" />
                  </Form.Item>
                </>
              )}
            </>
          )}
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={3} />
          </Form.Item>
          {sourceType !== 'builtin' && (
            <Alert
              type="info"
              showIcon
              message="注册后将异步下载、解包校验并探测兼容性，可在列表中查看进度与日志。"
            />
          )}
        </Form>
      </Modal>
      <EditPluginModal plugin={editing} onClose={() => setEditing(null)} />
      <UpgradePluginModal
        plugin={upgrading}
        onClose={() => setUpgrading(null)}
        onStarted={setAcquisitionFor}
      />
      <PluginAcquisitionDrawer
        plugin={plugins.data?.items.find((item) => item.id === acquisitionFor) ?? null}
        onClose={() => setAcquisitionFor(null)}
      />
    </div>
  )
}

function WheelsTab() {
  const client = useQueryClient()
  const wheels = useQuery({ queryKey: ['admin', 'wheels'], queryFn: adminApi.wheels })
  const [search, setSearch] = useState('')
  const [files, setFiles] = useState<UploadFile[]>([])
  const upload = useMutation({
    mutationFn: async () => {
      const selected = files
        .map((file) => file.originFileObj)
        .filter((file): file is RcFile => file != null)
      // The backend accepts only a zip of root-level .whl entries; the browser
      // packs the selected files into exactly that archive.
      const archive = await buildWheelsZip(selected)
      const data = new FormData()
      data.append('file', archive, 'wheels.zip')
      return adminApi.uploadWheels(data)
    },
    onSuccess: (result) => {
      setFiles([])
      void client.invalidateQueries({ queryKey: ['admin', 'wheels'] })
      message.success(`已上传 ${result.count} 个 wheel`)
    },
    onError: (err: Error) => message.error(err.message),
  })
  const remove = useMutation({
    mutationFn: (filename: string) => adminApi.deleteWheel(filename),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'wheels'] })
      message.success('wheel 已删除')
    },
    onError: (err: Error) => {
      if (err instanceof ApiError && err.code === 'wheel_in_use') {
        const skills = (err.detail?.skills as string[] | undefined) ?? []
        Modal.error({
          title: '无法删除 wheel',
          content: (
            <div>
              <p>以下启用的技能仍固定依赖该 wheel，删除会导致其下次启动失败：</p>
              {skills.length > 0 ? (
                <ul style={{ margin: '8px 0', paddingLeft: 20 }}>
                  {skills.map((skill) => (
                    <li key={skill}>{skill}</li>
                  ))}
                </ul>
              ) : null}
              <p>请先停用这些技能或调整其依赖。</p>
            </div>
          ),
        })
        return
      }
      message.error(err.message)
    },
  })

  const rows = wheels.data?.items ?? []
  const filtered = useMemo(() => {
    const query = search.trim().toLowerCase()
    if (!query) return rows
    return rows.filter(
      (row) =>
        row.filename.toLowerCase().includes(query) ||
        row.package.toLowerCase().includes(query),
    )
  }, [rows, search])
  const totalSize = rows.reduce((sum, row) => sum + row.size, 0)

  return (
    <div>
      <Space className="page-toolbar" wrap>
        <Input.Search
          allowClear
          placeholder="搜索文件名或包名"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          style={{ width: 260 }}
        />
        <Upload
          multiple
          accept=".whl"
          fileList={files}
          beforeUpload={() => false}
          onChange={({ fileList }) => setFiles(fileList)}
        >
          <Button>选择 .whl 文件</Button>
        </Upload>
        <Button
          type="primary"
          disabled={files.length === 0}
          loading={upload.isPending}
          onClick={() => upload.mutate()}
        >
          上传
        </Button>
        <Typography.Text type="secondary">
          共 {rows.length} 个 wheel，合计 {formatBytes(totalSize)}
        </Typography.Text>
      </Space>
      <Table
        rowKey="filename"
        loading={wheels.isLoading}
        dataSource={filtered}
        columns={[
          { title: '文件名', dataIndex: 'filename' },
          { title: '包', dataIndex: 'package', render: (value: string) => value || '—' },
          { title: '版本', dataIndex: 'version', render: (value: string) => value || '—' },
          {
            title: '大小',
            dataIndex: 'size',
            render: (value: number) => formatBytes(value),
          },
          {
            title: '修改时间',
            dataIndex: 'modified_at',
            render: (value: string) => new Date(value).toLocaleString(),
          },
          { title: 'Python Tag', dataIndex: 'python_tag' },
          {
            title: '兼容',
            dataIndex: 'compatible',
            render: (value: boolean) => (
              <Tag color={value ? 'success' : 'error'}>{value ? '兼容' : '不兼容'}</Tag>
            ),
          },
          {
            title: '引用',
            dataIndex: 'referenced_by',
            render: (skills: string[]) =>
              skills.length > 0 ? (
                <Space size={4} wrap>
                  {skills.map((skill) => (
                    <Tag key={skill}>{skill}</Tag>
                  ))}
                </Space>
              ) : (
                <Tag color="default">未被引用</Tag>
              ),
          },
          {
            title: '操作',
            render: (_: unknown, row: AdminWheel) => (
              <Popconfirm
                title={
                  row.referenced_by.length > 0
                    ? '仍被启用技能固定依赖，删除会被拒绝。确定尝试删除？'
                    : '删除该 wheel？删除不可恢复。'
                }
                okText="确定"
                okButtonProps={{ danger: true }}
                onConfirm={() => remove.mutate(row.filename)}
              >
                <Button size="small" danger>
                  删除
                </Button>
              </Popconfirm>
            ),
          },
        ]}
      />
    </div>
  )
}

export function CatalogPage() {
  return (
    <Card>
      <Tabs
        items={[
          { key: 'skills', label: '技能', children: <SkillsTab /> },
          { key: 'plugins', label: '插件', children: <PluginsTab /> },
          { key: 'models', label: '模型', children: <ModelsTab /> },
          { key: 'wheels', label: 'Python 包', children: <WheelsTab /> },
        ]}
      />
    </Card>
  )
}
