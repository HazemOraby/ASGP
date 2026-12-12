import { defineConfig, devices } from '@playwright/test'

// Dashboard end-to-end tests (ASGP-69) against a running Compose stack. See e2e/README.md.
// E2E_RECORD=1 slows the run down and captures the owner flow frame by frame at 1280x800
// (the README GIF is made from those frames, see e2e/README.md).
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
    viewport: record ? { width: 1280, height: 800 } : { width: 1440, height: 900 },
    launchOptions: { slowMo: record ? 250 : 0 },
  },
  projects: [{
    name: 'chromium',
    use: { ...devices['Desktop Chrome'], viewport: record ? { width: 1280, height: 800 } : { width: 1440, height: 900 } },
  }],
})
