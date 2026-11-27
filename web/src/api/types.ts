export interface UserView {
  id: string
  username: string
  display_name: string
  role: 'admin' | 'user'
  must_change_password: boolean
}

export interface QuotaView {
  period_start: string
  token_limit: number | null
  token_used: number
  reset_at: string
  exhausted: boolean
}

export interface PortalProject {
  id: string
  key: string
  name: string
  description: string
  group: { id: string; weight: number }
  quota: QuotaView
}