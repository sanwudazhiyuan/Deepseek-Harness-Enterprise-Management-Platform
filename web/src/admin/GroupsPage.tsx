import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Button,
  Drawer,
  Form,
  Input,
  InputNumber,
  Modal,
  Popconfirm,
  Select,
  Space,
  Table,
  message,
} from 'antd'
import { useState } from 'react'
import { adminApi, type AdminGroup } from './api'

interface GroupForm {
  name: string
  description?: string
  max_active_turns?: number | null
}

function EditModal({ group, onClose }: { group: AdminGroup | null; onClose: () => void }) {
  const client = useQueryClient()
  const [form] = Form.useForm<GroupForm>()
  const save = useMutation({
    mutationFn: (values: GroupForm) => adminApi.editGroup(group!.id, values),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'groups'] })
      message.success('组已更新')
      onClose()
    },
    onError: (err: Error) => message.error(err.message),
  })
  return (
    <Modal
      title="编辑组"
      open={group != null}
      onCancel={onClose}
      onOk={() => form.submit()}
      confirmLoading={save.isPending}
      destroyOnClose
    >
      <Form
        form={form}
        layout="vertical"
        onFinish={(values) => save.mutate(values)}
        initialValues={group ?? {}}
      >
        <Form.Item name="name" label="名称" rules={[{ required: true }]}>
          <Input />
        </Form.Item>
        <Form.Item name="description" label="描述">
          <Input.TextArea rows={3} />
        </Form.Item>
        <Form.Item name="max_active_turns" label="默认每用户并发（留空不限）">
          <InputNumber min={1} max={50} style={{ width: '100%' }} />
        </Form.Item>
      </Form>
    </Modal>
  )
}

function MembersDrawer({
  group,
  onClose,
}: {
  group: AdminGroup | null
  onClose: () => void
}) {
  const client = useQueryClient()
  const users = useQuery({ queryKey: ['admin', 'users'], queryFn: adminApi.users })
  const [memberIds, setMemberIds] = useState<string[]>([])
  const [loadedFor, setLoadedFor] = useState<string | null>(null)
  // Seed once per opened group (the drawer stays mounted).
  if (group != null && loadedFor !== group.id) {
    setLoadedFor(group.id)
    setMemberIds(group.member_ids)
  }
  const save = useMutation({
    mutationFn: () => adminApi.replaceMembers(group!.id, memberIds),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'groups'] })
      message.success('成员已保存')
      onClose()
    },
    onError: (err: Error) => message.error(err.message),
  })
  return (
    <Drawer
      title={`成员 — ${group?.name ?? ''}`}
      open={group != null}
      onClose={onClose}
      width={420}
      extra={
        <Button type="primary" onClick={() => save.mutate()} loading={save.isPending}>
          保存成员
        </Button>
      }
    >
      <Select
        mode="multiple"
        value={memberIds}
        onChange={setMemberIds}
        placeholder="选择用户"
        style={{ width: '100%' }}
        optionFilterProp="label"
        options={(users.data?.items ?? []).map((user) => ({
          value: user.id,
          label: `${user.username}${user.display_name ? ` (${user.display_name})` : ''}`,
        }))}
      />
    </Drawer>
  )
}

export function GroupsPage() {
  const client = useQueryClient()
  const groups = useQuery({ queryKey: ['admin', 'groups'], queryFn: adminApi.groups })
  const users = useQuery({ queryKey: ['admin', 'users'], queryFn: adminApi.users })
  const [open, setOpen] = useState(false)
  const [editing, setEditing] = useState<AdminGroup | null>(null)
  const [membersFor, setMembersFor] = useState<AdminGroup | null>(null)
  const [form] = Form.useForm<GroupForm>()
  const create = useMutation({
    mutationFn: adminApi.createGroup,
    onSuccess: () => {
      setOpen(false)
      form.resetFields()
      void client.invalidateQueries({ queryKey: ['admin', 'groups'] })
      message.success('组已创建')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const remove = useMutation({
    mutationFn: adminApi.deleteGroup,
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['admin', 'groups'] })
      message.success('组已删除')
    },
    onError: (err: Error) => message.error(err.message),
  })
  const usernames = (ids: string[]) =>
    ids.map((id) => users.data?.items.find((user) => user.id === id)?.username ?? id)

  const columns = [
    { title: '名称', dataIndex: 'name' },
    { title: '描述', dataIndex: 'description' },
    {
      title: '成员',
      render: (_: unknown, row: AdminGroup) => {
        const names = usernames(row.member_ids)
        return names.length > 4
          ? `${names.slice(0, 4).join('、')} 等 ${names.length} 人`
          : names.join('、') || '—'
      },
    },
    { title: '默认并发', render: (_: unknown, row: AdminGroup) => row.max_active_turns ?? '不限' },
    {
      title: '操作',
      render: (_: unknown, row: AdminGroup) => (
        <Space>
          <Button size="small" onClick={() => setEditing(row)}>
            编辑
          </Button>
          <Button size="small" onClick={() => setMembersFor(row)}>
            成员
          </Button>
          <Popconfirm title="删除该组？组内用户将失去其授权" onConfirm={() => remove.mutate(row.id)}>
            <Button size="small" danger>
              删除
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
          创建组
        </Button>
      </Space>
      <Table
        rowKey="id"
        columns={columns}
        dataSource={groups.data?.items ?? []}
        loading={groups.isLoading}
      />
      <Modal
        title="创建组"
        open={open}
        onCancel={() => setOpen(false)}
        onOk={() => form.submit()}
        confirmLoading={create.isPending}
        destroyOnClose
      >
        <Form form={form} layout="vertical" onFinish={(values) => create.mutate(values)}>
          <Form.Item name="name" label="名称" rules={[{ required: true }]}>
            <Input />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <Input.TextArea rows={3} />
          </Form.Item>
          <Form.Item name="max_active_turns" label="默认每用户并发">
            <InputNumber min={1} max={50} style={{ width: '100%' }} />
          </Form.Item>
        </Form>
      </Modal>
      <EditModal group={editing} onClose={() => setEditing(null)} />
      <MembersDrawer group={membersFor} onClose={() => setMembersFor(null)} />
    </div>
  )
}