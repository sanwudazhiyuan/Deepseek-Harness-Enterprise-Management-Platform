import react from '@vitejs/plugin-react'
import { configDefaults, defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [react()],
  base: '/',
  build: { outDir: 'dist', sourcemap: true },
  server: {
    proxy: {
      '/api': 'http://127.0.0.1:8000',
      '/dsh': 'http://127.0.0.1:8000',
    },
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test-setup.ts'],
    // `e2e/` holds Playwright specs: they need a running server and a browser,
    // and collecting them here fails with "test() was called outside a test
    // run". `pnpm e2e` runs them.
    exclude: [...configDefaults.exclude, 'e2e/**'],
  },
})