import { Route, Routes } from 'react-router-dom'
import { AppRoutes } from './routes'

export function App() {
  return (
    <Routes>
      <Route path="*" element={<AppRoutes />} />
    </Routes>
  )
}