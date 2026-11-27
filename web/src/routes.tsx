import type { ReactElement } from 'react'
import { Navigate, Route, Routes } from 'react-router-dom'
import { AdminLayout } from './admin/AdminLayout'
import { AuditPage } from './admin/AuditPage'
import { CatalogPage } from './admin/CatalogPage'
import { ConversationsPage } from './admin/ConversationsPage'
import { GroupsPage } from './admin/GroupsPage'
import { ProjectsPage } from './admin/ProjectsPage'
import { UsagePage } from './admin/usage/UsagePage'
import { UsersPage } from './admin/UsersPage'
import { useAuth } from './auth/AuthProvider'
import { ChangePasswordPage } from './pages/ChangePasswordPage'
import { LoginPage } from './pages/LoginPage'
import { PortalHome } from './pages/PortalHome'

function RequireAuth({ children }: { children: ReactElement }) {
  const { user, loading } = useAuth()
  if (loading) return <div className="page-loading">加载中…</div>
  if (user === null) return <Navigate to="/login" replace />
  // Every non-auth route answers 403 password_change_required until the
  // fresh account rotates its initial password, so send it there first.
  if (user.must_change_password) return <Navigate to="/change-password" replace />
  return children
}

function RequireSession({ children }: { children: ReactElement }) {
  const { user, loading } = useAuth()
  if (loading) return <div className="page-loading">加载中…</div>
  if (user === null) return <Navigate to="/login" replace />
  return children
}

function RequireAdmin({ children }: { children: ReactElement }) {
  const { user, loading } = useAuth()
  if (loading) return <div className="page-loading">加载中…</div>
  if (user === null) return <Navigate to="/login" replace />
  if (user.must_change_password) return <Navigate to="/change-password" replace />
  if (user.role !== 'admin') return <div className="page-loading">需要管理员权限</div>
  return children
}

export function AppRoutes() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        path="/change-password"
        element={
          <RequireSession>
            <ChangePasswordPage />
          </RequireSession>
        }
      />
      <Route
        path="/"
        element={
          <RequireAuth>
            <PortalHome />
          </RequireAuth>
        }
      />
      <Route
        path="/admin"
        element={
          <RequireAdmin>
            <AdminLayout />
          </RequireAdmin>
        }
      >
        <Route index element={<UsagePage />} />
        <Route path="users" element={<UsersPage />} />
        <Route path="groups" element={<GroupsPage />} />
        <Route path="projects" element={<ProjectsPage />} />
        <Route path="catalog" element={<CatalogPage />} />
        {/* 总览 and 用量 were the same dashboard; old bookmarks land on 总览. */}
        <Route path="usage" element={<Navigate to="/admin" replace />} />
        <Route path="conversations" element={<ConversationsPage />} />
        <Route path="audit" element={<AuditPage />} />
      </Route>
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}