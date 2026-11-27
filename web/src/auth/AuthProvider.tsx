import { createContext, useContext, type ReactNode } from 'react'
import { useMe } from '../api/hooks'
import type { UserView } from '../api/types'

interface AuthState {
  user: UserView | null
  loading: boolean
}

const AuthContext = createContext<AuthState>({ user: null, loading: true })

export function AuthProvider({ children }: { children: ReactNode }) {
  const { data, isLoading } = useMe()
  return (
    <AuthContext.Provider value={{ user: data?.user ?? null, loading: isLoading }}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth(): AuthState {
  return useContext(AuthContext)
}