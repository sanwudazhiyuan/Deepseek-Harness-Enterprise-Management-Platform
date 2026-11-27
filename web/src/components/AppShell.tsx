import { LogoutOutlined } from '@ant-design/icons'
import { Button, Layout, Space, Typography } from 'antd'
import type { ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { useLogout } from '../api/hooks'
import type { UserView } from '../api/types'

export function AppShell({ user, children }: { user: UserView; children: ReactNode }) {
  const logout = useLogout()
  return (
    <Layout className="app-shell">
      <Layout.Header className="app-header">
        <Typography.Text strong className="app-brand">
          DSH Platform
        </Typography.Text>
        <Space className="app-nav">
          {user.role === 'admin' ? (
            <Link className="app-nav-link" to="/admin">
              管理台
            </Link>
          ) : null}
          <Typography.Text>{user.display_name || user.username}</Typography.Text>
          <Button icon={<LogoutOutlined />} onClick={() => logout.mutate()}>
            退出
          </Button>
        </Space>
      </Layout.Header>
      <Layout.Content className="app-content">{children}</Layout.Content>
    </Layout>
  )
}