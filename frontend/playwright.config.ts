import { defineConfig, devices } from '@playwright/test'

// Dashboard end-to-end tests (ASGP-69) against a running Compose stack. See e2e/README.md.
// E2E_RECORD=1 records a slowed-down video of the run (the README GIF is made from it).
const record = Boolean(process.env.E2E_RECORD)

export default defineConfig({
  testDir: './e2e',
  outputDir: './e2e-results',
  timeout: 300_000,
  expect: { timeout: 20_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  forbidOnly: Boolean(process.env.CI),
  reporter: [['list'], ['html', { open: 'never', outputFolder: 'playwright-report' }]],
  use: {
    baseURL: process.env.E2E_DASHBOARD_URL ?? 'https://localhost:4173',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: record ? 'on' : 'off',
    viewport: { width: 1440, height: 900 },
    launchOptions: { slowMo: record ? 350 : 0 },
  },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'], viewport: { width: 1440, height: 900 } } }],
})
