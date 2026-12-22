import { test, expect } from '@playwright/test'
import { readFileSync } from 'node:fs'

// Isolate the real dashboard styles from API data and test OS/explicit precedence.
const css = ['index.css', 'dashboard.css']
  .map(file => readFileSync(new URL('../src/' + file, import.meta.url), 'utf8')).join('\n')

for (const os of ['light', 'dark'] as const) {
  for (const preference of ['system', 'light', 'dark'] as const) {
    test(`dashboard surfaces: ${preference} with ${os} OS`, async ({ page }) => {
      await page.emulateMedia({ colorScheme: os })
      await page.setContent('<main class="app-shell"><div class="card">Panel</div><span class="nav-count">12</span><div class="system-state">API reachable</div><span class="decision allow">ALLOW</span><span class="decision block">BLOCK</span><span class="decision escalate">ESCALATE</span><pre>code</pre><div class="matrix-row"><span>Research</span></div></main>')
      await page.addStyleTag({ content: css })
      if (preference !== 'system') {
        await page.evaluate('document.documentElement.dataset.theme = ' + JSON.stringify(preference))
      }
      const light = preference === 'light' || (preference === 'system' && os === 'light')
      await expect(page.locator('.card')).toHaveCSS('background-color', light ? 'rgb(255, 255, 255)' : 'rgb(27, 32, 38)')
      await expect(page.locator('.decision.allow')).toHaveCSS('color', light ? 'rgb(30, 116, 73)' : 'rgb(98, 195, 145)')
      await expect(page.locator('.decision.block')).toHaveCSS('color', light ? 'rgb(176, 42, 34)' : 'rgb(240, 138, 130)')
      await expect(page.locator('.system-state')).toHaveCSS('color', light ? 'rgb(29, 34, 40)' : 'rgb(229, 232, 235)')
    })
  }
}
