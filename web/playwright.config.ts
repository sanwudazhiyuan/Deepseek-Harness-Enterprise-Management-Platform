import { defineConfig, devices } from '@playwright/test'

// The API and the SPA it serves are started by scripts/e2e_smoke.sh; this
// config only tells the browser where they are. Leaving the URL unset makes a
// bare `pnpm e2e` hit a locally started server on the default port.
export default defineConfig({
  testDir: './e2e',
  fullyParallel: false,
  workers: 1,
  reporter: 'list',
  timeout: 30_000,
  use: {
    baseURL: process.env.DSHP_E2E_BASE_URL ?? 'http://127.0.0.1:8099',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
})