import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Alert,
  Button,
  Drawer,
  Form,
  Input,
  Modal,
  Space,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { useState } from 'react'
import { adminApi, type AdminProject, type ProjectApiKey } from './api'

function formatMoment(value: string | null): string {
  return value ? new Date(value).toLocaleString() : '从未'
}

/**
 * Project API keys for the external (M2M) entry.
 *
 * The plaintext exists only in the creation response: the drawer shows it once
 * in a modal and never fetches it again. Revocation requires typing the key's
 * prefix, which is what an operator can read back from this list.
 */
export function ProjectKeysDrawer({
  project,
  onClose,
}: {
  project: AdminProject | null
  onClose: () => void
}) {
  const client = useQueryClient()
  const [form] = Form.useForm<{ label?: string }>()
  const [issued, setIssued] = useState<string | null>(null)
  const [revoking, setRevoking] = useState<ProjectApiKey | null>(null)
  const [confirmText, setConfirmText] = useState('')

  const keys = useQuery({
    queryKey: ['admin', 'project-keys', project?.id],
    queryFn: () => adminApi.projectApiKeys(project!.id),
    enabled: project != null,
  })

  const refresh = () => {
    void client.invalidateQueries({ queryKey: ['admin', 'project-keys', project?.id] })
  }

  const create = useMutation({
    mutationFn: (label: string) => adminApi.createProjectApiKey(project!.id, label),
    onSuccess: (result) => {
      setIssued(result.key)
      form.resetFields()
      refresh()
    },
    onError: (err: Error) => message.error(err.message),
  })

  const revoke = useMutation({
    mutationFn: (keyId: string) => adminApi.revokeProjectApiKey(project!.id, keyId),
    onSuccess: () => {
      setRevoking(null)
      setConfirmText('')
      refresh()
      message.success('密钥已吊销')
    },
    onError: (err: Error) => message.error(err.message),
  })

  const copyIssued = async () => {
    if (issued == null) return
    if (!navigator.clipboard) {
      message.error('当前环境不支持剪贴板，请手动选择并复制')
      return
    }
    try {
      await navigator.clipboard.writeText(issued)
      message.success('已复制')
    } catch {
      message.error('复制失败，请手动选择并复制')
    }
  }

  const columns = [
    {
      title: '前缀',
      dataIndex: 'key_prefix',
      render: (value: string) => <Typography.Text code>{value}</Typography.Text>,
    },
    { title: '标签', dataIndex: 'label', render: (value: string) => value || '—' },
    {
      title: '状态',
      dataIndex: 'status',
      render: (value: string) => (
        <Tag color={value === 'active' ? 'green' : 'default'}>{value}</Tag>
      ),
    },
    { title: '最近使用', dataIndex: 'last_used_at', render: formatMoment },
    { title: '创建时间', dataIndex: 'created_at', render: formatMoment },
    {
      title: '操作',
      render: (_: unknown, row: ProjectApiKey) => (
        <Button
          size="small"
          danger
          disabled={row.status === 'revoked'}
          onClick={() => {
            setConfirmText('')
            setRevoking(row)
          }}
        >
          吊销
        </Button>
      ),
    },
  ]

  return (
    <Drawer
      title={`外部接入 — ${project?.name ?? ''}`}
      open={project != null}
      onClose={onClose}
      width={640}
    >
      <Form
        form={form}
        layout="inline"
        style={{ marginBottom: 16 }}
        onFinish={(values) => create.mutate(values.label ?? '')}
      >
        <Form.Item name="label" label="标签">
          <Input placeholder="例如 ci-pipeline" maxLength={128} />
        </Form.Item>
        <Form.Item>
          <Button type="primary" htmlType="submit" loading={create.isPending}>
            签发密钥
          </Button>
        </Form.Item>
      </Form>
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message="外部系统使用 Authorization: Bearer <密钥> 调用 /api/integration/open，再用同一密钥访问 /dsh/<实例>/。"
      />
      <Table
        rowKey="id"
        size="small"
        columns={columns}
        dataSource={keys.data?.items ?? []}
        loading={keys.isLoading}
        pagination={false}
      />

      <Modal
        title="密钥已签发"
        open={issued != null}
        onCancel={() => setIssued(null)}
        destroyOnHidden
        footer={[
          <Button key="copy" onClick={() => void copyIssued()}>
            复制
          </Button>,
          <Button key="close" type="primary" onClick={() => setIssued(null)}>
            我已保存
          </Button>,
        ]}
      >
        <Alert
          type="warning"
          showIcon
          message="此密钥只显示一次，关闭后无法再次查看。丢失只能吊销后重新签发。"
          style={{ marginBottom: 16 }}
        />
        <Typography.Paragraph>
          <Typography.Text code data-testid="issued-key">
            {issued ?? ''}
          </Typography.Text>
        </Typography.Paragraph>
      </Modal>

      <Modal
        title="吊销密钥"
        open={revoking != null}
        onCancel={() => setRevoking(null)}
        okText="确认吊销"
        okButtonProps={{
          danger: true,
          disabled: confirmText.trim() !== (revoking?.key_prefix ?? ''),
        }}
        confirmLoading={revoke.isPending}
        onOk={() => revoke.mutate(revoking!.id)}
        destroyOnHidden
      >
        <Space direction="vertical" style={{ width: '100%' }}>
          <span>
            吊销后该密钥立即失效，无法恢复。请输入密钥前缀{' '}
            <Typography.Text code>{revoking?.key_prefix}</Typography.Text> 以确认。
          </span>
          <Input
            value={confirmText}
            onChange={(event) => setConfirmText(event.target.value)}
            placeholder="输入密钥前缀"
            aria-label="确认密钥前缀"
          />
        </Space>
      </Modal>
    </Drawer>
  )
}