import { Alert, Button, Card, Empty, List, Space, Tag, Typography, message } from 'antd'
import { useState } from 'react'
import { useOpenProject, usePortalProjects, waitForEdge, waitForInstance } from '../api/hooks'
import type { PortalProject } from '../api/types'
import { useAuth } from '../auth/AuthProvider'
import { AppShell } from '../components/AppShell'
import { QuotaBar } from '../components/QuotaBar'

export function PortalHome() {
  const { user } = useAuth()
  const projects = usePortalProjects()
  const open = useOpenProject()
  const [opening, setOpening] = useState<string | null>(null)

  const enter = async (project: PortalProject) => {
    setOpening(project.id)
    try {
      const result = await open.mutateAsync(project.id)
      // An idempotent open (already running) answers 200 with a direct url
      // and no status_url; only a fresh 202 needs polling.
      const publicId =
        result.status_url == null ? result.public_id : await waitForInstance(result.status_url)
      const target = result.url ?? `/dsh/${publicId}/`
      await waitForEdge(target)
      window.location.assign(target)
    } catch (err) {
      message.error((err as Error).message)
      setOpening(null)
    }
  }

  if (user === null) return null
  return (
    <AppShell user={user}>
      <Typography.Title level={4}>我的项目</Typography.Title>
      {projects.isError ? (
        <Alert
          type="error"
          message={(projects.error as Error).message || '加载项目失败'}
          showIcon
        />
      ) : null}
      {projects.data?.items.length === 0 ? <Empty description="暂无可访问的项目" /> : null}
      <List
        grid={{ gutter: 16, xs: 1, md: 2, xl: 3 }}
        dataSource={projects.data?.items ?? []}
        loading={projects.isLoading}
        renderItem={(project) => (
          <List.Item>
            <Card
              title={project.name}
              extra={<Tag>{project.key}</Tag>}
              actions={[
                <Button
                  key="open"
                  type="primary"
                  loading={opening === project.id}
                  disabled={opening !== null && opening !== project.id}
                  onClick={() => void enter(project)}
                >
                  进入项目
                </Button>,
              ]}
            >
              <Space direction="vertical" size="small" style={{ width: '100%' }}>
                <Typography.Text type="secondary">{project.description}</Typography.Text>
                <QuotaBar quota={project.quota} />
                <Typography.Text type="secondary">
                  组权重 {project.group.weight} · 重置{' '}
                  {new Date(project.quota.reset_at).toLocaleDateString()}
                </Typography.Text>
              </Space>
            </Card>
          </List.Item>
        )}
      />
    </AppShell>
  )
}