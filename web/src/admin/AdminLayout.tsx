import {
  AppstoreOutlined,
  DatabaseOutlined,
  FileSearchOutlined,
  MessageOutlined,
  ProjectOutlined,
  TeamOutlined,
  UserOutlined,
} from '@ant-design/icons'
import { Layout, Menu, type MenuProps } from 'antd'
import { Link, Outlet, useLocation } from 'react-router-dom'

const items: MenuProps['items'] = [
  { key: '/admin', icon: <AppstoreOutlined />, label: <Link to="/admin">总览</Link> },
  { key: '/admin/users', icon: <UserOutlined />, label: <Link to="/admin/users">用户</Link> },
  { key: '/admin/groups', icon: <TeamOutlined />, label: <Link to="/admin/groups">组</Link> },
  {
    key: '/admin/projects',
    icon: <ProjectOutlined />,
    label: <Link to="/admin/projects">项目</Link>,
  },
  {
    key: '/admin/catalog',
    icon: <DatabaseOutlined />,
    label: <Link to="/admin/catalog">技能 / 插件 / 模型</Link>,
  },
  {
    key: '/admin/conversations',
    icon: <MessageOutlined />,
    label: <Link to="/admin/conversations">会话</Link>,
  },
  {
    key: '/admin/audit',
    icon: <FileSearchOutlined />,
    label: <Link to="/admin/audit">审计</Link>,
  },
]

export function AdminLayout() {
  const location = useLocation()
  return (
    <Layout className="admin-layout">
      <Layout.Sider width={220} theme="light">
        <div className="admin-brand">
          <span>DSH 管理台</span>
          <Link className="admin-back" to="/">
            返回门户
          </Link>
        </div>
        <Menu mode="inline" selectedKeys={[location.pathname]} items={items} />
      </Layout.Sider>
      <Layout>
        <Layout.Content className="admin-content">
          <Outlet />
        </Layout.Content>
      </Layout>
    </Layout>
  )
}