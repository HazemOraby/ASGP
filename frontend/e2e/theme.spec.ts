import { test, expect } from '@playwright/test'
import { readFileSync } from 'node:fs'

// Isolate the real dashboard styles from API data and test OS/explicit precedence.
const css = ['index.css', 'App.css', 'dashboard.css']
  .map(file => readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')).join('\n')

for (const os of ['light', 'dark'] as const) {
  for (const preference of ['system', 'light', 'dark'] as const) {
    test(`dashboard surfaces: ${preference} with ${os} OS`, async ({ page }) => {
      await page.emulateMedia({ colorScheme: os })
      await page.setContent('<main class="app-shell"><div class="card">Panel</div><span class="nav-count">12</span><div class="system-state">Gateway connected</div><span class="decision allow">ALLOW</span><span class="decision block">BLOCK</span><span class="decision escalate">ESCALATE</span><pre>code</pre><div class="matrix-row"><span>Research</span></div></main>')
      await page.addStyleTag({ content: css })
      if (preference !== 'system') {
        await page.evaluate('document.documentElement.dataset.theme = ' + JSON.stringify(preference))
      }
      const light = preference === 'light' || (preference === 'system' && os === 'light')
      await expect(page.locator('.card')).toHaveCSS('background-color', light ? 'rgb(255, 255, 255)' : 'rgb(17, 23, 34)')
      await expect(page.locator('.decision.allow')).toHaveCSS('color', light ? 'rgb(8, 99, 71)' : 'rgb(83, 214, 161)')
      await expect(page.locator('.decision.block')).toHaveCSS('color', light ? 'rgb(163, 38, 53)' : 'rgb(255, 118, 127)')
      await expect(page.locator('.system-state')).toHaveCSS('color', light ? 'rgb(52, 70, 93)' : 'rgb(199, 208, 223)')
    })
  }
}
