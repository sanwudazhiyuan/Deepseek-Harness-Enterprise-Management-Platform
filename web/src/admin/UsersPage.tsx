import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Button,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  Tag,
  message,
} from 'antd'
import { useState } from 'react'
import { ApiError } from '../api/client'
import { adminApi, type AdminUser } from './api'
import { useReauth } from './reauth'

interface UserForm {
  username: string
  password: string
  display_name?: string
  role?: 'user' | 'admin'
}

/** Chinese labels for the reference tables a hard delete can be blocked by. */
const REFERENCE_LABEL: Record<string, string> = {
  conversations: '会话',
  usage_records: '用量记录',
  instances: '实例',
  conversation_views: '会话查看记录',
  audit_events: '审计事件',
  external_identities: '外部身份',
}

type StatusFilter = 'all' | 'active' | 'disabled'

function EditModal({ user, onClose }: { user: AdminUser | null; onClose: () => void }) {
  const client = useQueryClient()
  const reauth = useReauth()
  const [form] = Form.useForm()
  const save = useMutation({
    mutationFn: (values: {
      display_name?: string
      role?: string
      status?: string
      max_active_turns?: number | null
    }) =>
      // Absent display_name leaves it untouched server-side; "" is a valid clear.
      adminApi.patchUser(user!.id, values),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'users'] })
      message.success('用户已更新')
      onClose()
    },
  })
  return (
    <>
      <Modal
        title="编辑用户"
        open={user != null}
        onCancel={onClose}
        onOk={() => form.submit()}
        confirmLoading={save.isPending}
        destroyOnClose
      >
        <Form
          form={form}
          layout="vertical"
          onFinish={(values) => void reauth.run(async () => save.mutateAsync(values))}
          initialValues={user ?? {}}
        >
          <Form.Item name="display_name" label="显示名">
            <Input />
          </Form.Item>
          <Form.Item name="role" label="角色">
            <Select
              options={[
                { value: 'user', label: '用户' },
                { value: 'admin', label: '管理员' },
              ]}
            />
          </Form.Item>
          <Form.Item name="status" label="状态">
            <Select
              options={[
                { value: 'active', label: 'active' },
                { value: 'disabled', label: 'disabled' },
              ]}
            />
          </Form.Item>
          <Form.Item name="max_active_turns" label="每用户并发上限（留空用组默认）">
            <InputNumber min={1} max={50} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>
      {reauth.modal}
    </>
  )
}

function ResetPasswordModal({
  user,
  onClose,
}: {
  user: AdminUser | null
  onClose: () => void
}) {
  const reauth = useReauth()
  const [form] = Form.useForm<{ password: string }>()
  const [busy, setBusy] = useState(false)
  const submit = async (values: { password: string }) => {
    setBusy(true)
    await reauth.run(
      () => adminApi.resetPassword(user!.id, values.password),
      () => {
        message.success('密码已重置，用户下次登录需修改')
        onClose()
      },
    )
    setBusy(false)
  }
  return (
    <>
      <Modal
        title={`重置密码 — ${user?.username ?? ''}`}
        open={user != null}
        onCancel={onClose}
        onOk={() => form.submit()}
        confirmLoading={busy}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={(values) => void submit(values)}>
          <Form.Item
            name="password"
            label="新密码"
            rules={[{ required: true, min: 12, message: '至少 12 位' }]}
          >
            <Input.Password autoComplete="new-password" />
          </Form.Item>
        </Form>
      </Modal>
      {reauth.modal}
    </>
  )
}

export function UsersPage() {
  const client = useQueryClient()
  const reauth = useReauth()
  const users = useQuery({ queryKey: ['admin', 'users'], queryFn: adminApi.users })
  const groups = useQuery({ queryKey: ['admin', 'groups'], queryFn: adminApi.groups })
  const [open, setOpen] = useState(false)
  const [editing, setEditing] = useState<AdminUser | null>(null)
  const [passwordFor, setPasswordFor] = useState<AdminUser | null>(null)
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [form] = Form.useForm<UserForm>()
  const create = useMutation({
    mutationFn: adminApi.createUser,
    onSuccess: () => {
      setOpen(false)
      form.resetFields()
      void client.invalidateQueries({ queryKey: ['admin', 'users'] })
      message.success('用户已创建')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const groupNames = (userId: string) =>
    (groups.data?.items ?? [])
      .filter((group) => group.member_ids.includes(userId))
      .map((group) => group.name)

  // Render the 409 breakdown instead of the generic toast; true means handled.
  const showDeleteError = (err: unknown): boolean => {
    if (!(err instanceof ApiError) || err.code !== 'user_in_use') return false
    const references = Object.entries((err.detail ?? {}) as Record<string, number>).filter(
      ([, count]) => count > 0,
    )
    Modal.error({
      title: '无法删除用户',
      content: (
        <div>
          {references.length > 0 ? (
            <>
              <p>该用户仍被以下数据引用，无法删除：</p>
              <ul style={{ margin: '8px 0', paddingLeft: 20 }}>
                {references.map(([table, count]) => (
                  <li key={table}>{`${REFERENCE_LABEL[table] ?? table}：${count}`}</li>
                ))}
              </ul>
            </>
          ) : (
            <p>该用户仍被其他历史记录引用，无法删除。</p>
          )}
          <p>如仍需保留账号，请改用“停用”。</p>
        </div>
      ),
    })
    return true
  }

  const columns = [
    { title: '用户名', dataIndex: 'username' },
    { title: '显示名', dataIndex: 'display_name' },
    { title: '角色', dataIndex: 'role', render: (value: string) => <Tag>{value}</Tag> },
    {
      title: '状态',
      dataIndex: 'status',
      render: (value: AdminUser['status']) => (
        <Tag color={value === 'active' ? 'success' : 'default'}>
          {value === 'active' ? '启用' : '停用'}
        </Tag>
      ),
    },
    {
      title: '所属组',
      render: (_: unknown, row: AdminUser) => (
        <Space size={4} wrap>
          {groupNames(row.id).map((name) => (
            <Tag key={name}>{name}</Tag>
          ))}
        </Space>
      ),
    },
    { title: '并发', render: (_: unknown, row: AdminUser) => row.max_active_turns ?? '组默认' },
    {
      title: '操作',
      render: (_: unknown, row: AdminUser) => (
        <Space>
          <Button size="small" onClick={() => setEditing(row)}>
            编辑
          </Button>
          <Button size="small" onClick={() => setPasswordFor(row)}>
            重置密码
          </Button>
          <Button
            size="small"
            onClick={() => {
              void reauth.run(
                () => adminApi.unlockUser(row.id),
                () => {
                  void client.invalidateQueries({ queryKey: ['admin', 'users'] })
                  message.success('已解锁')
                },
              )
            }}
          >
            解锁
          </Button>
          <Button
            size="small"
            onClick={() => {
              void reauth.run(
                () =>
                  adminApi.patchUser(row.id, {
                    status: row.status === 'active' ? 'disabled' : 'active',
                  }),
                () => {
                  void client.invalidateQueries({ queryKey: ['admin', 'users'] })
                  message.success(row.status === 'active' ? '用户已停用' : '用户已启用')
                },
              )
            }}
          >
            {row.status === 'active' ? '停用' : '启用'}
          </Button>
          <Popconfirm
            title="删除该用户？"
            description="删除不可恢复；仍有历史数据引用时会被拒绝。"
            okText="确定"
            okButtonProps={{ danger: true }}
            onConfirm={() => {
              void reauth.run(
                () => adminApi.deleteUser(row.id),
                () => {
                  void client.invalidateQueries({ queryKey: ['admin', 'users'] })
                  message.success('用户已删除')
                },
                showDeleteError,
              )
            }}
          >
            <Button size="small" danger>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ]

  const rows = users.data?.items ?? []
  const visibleRows =
    statusFilter === 'all' ? rows : rows.filter((row) => row.status === statusFilter)

  return (
    <div>
      <Space className="page-toolbar">
        <Button type="primary" onClick={() => setOpen(true)}>
          创建用户
        </Button>
        <Select<StatusFilter>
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
        columns={columns}
        dataSource={visibleRows}
        loading={users.isLoading}
      />
      <Modal
        title="创建用户"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={create.isPending}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={(values) => create.mutate(values)}>
          <Form.Item name="username" label="用户名" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="password" label="初始密码" rules={[{ required: true, min: 12 }]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item name="display_name" label="显示名">
            <Input />
          </Form.Item>
          <Form.Item name="role" label="角色" initialValue="user">
            <Select
              options={[
                { value: 'user', label: '用户' },
                { value: 'admin', label: '管理员' },
              ]}
            />
          </Form.Item>
        </Form>
      </Modal>
      <EditModal user={editing} onClose={() => setEditing(null)} />
      <ResetPasswordModal user={passwordFor} onClose={() => setPasswordFor(null)} />
      {reauth.modal}
    </div>
  )
}