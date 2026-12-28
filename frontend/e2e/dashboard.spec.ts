/**
 * Dashboard end to end in a real browser (ASGP-69), against the Compose stack.
 *
 * The Design v4 demo agent runs with `--confirm dashboard --approve dashboard`, so the human
 * steps happen here, in the dashboard: sign in with the user's key, confirm the agent's draft in
 * Intent Drafts and hand the intent token to the agent, approve the upload in Approvals, then
 * check the command center and the session (blocks and a valid audit chain). Finally another
 * user's key must see none of it (owner-only access), and so must an admin key on the API.
 */
import { expect, test, type Page } from '@playwright/test'
import { spawn, type ChildProcess } from 'node:child_process'
import { mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

const REPO = fileURLToPath(new URL('../..', import.meta.url))
const API = process.env.E2E_API_URL ?? 'http://127.0.0.1:8000/api/v1'
const USER_KEY = process.env.E2E_USER_KEY ?? 'dev-user-key-change-me'
const ADMIN_KEY = process.env.E2E_ADMIN_KEY ?? 'dev-admin-key-change-me'
const OTHER_KEY = process.env.E2E_OTHER_USER_KEY ?? 'dev-other-key-change-me'
const DEMO_COMMAND = process.env.E2E_DEMO_COMMAND ??
  'docker compose --profile demo run --rm -T --no-deps -e PYTHONUNBUFFERED=1 demo-agent ' +
  'python -m demo.run_v4_demo ' +
  '--base-url http://backend:8000 --confirm dashboard --approve dashboard'

class DemoAgent {
  output = ''
  private readonly process: ChildProcess
  readonly exited: Promise<number | null>

  constructor(command: string) {
    this.process = spawn(command, {
      cwd: REPO, shell: true, stdio: ['pipe', 'pipe', 'pipe'],
      env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
    })
    const collect = (chunk: Buffer) => { this.output += chunk.toString() }
    this.process.stdout?.on('data', collect)
    this.process.stderr?.on('data', collect)
    this.exited = new Promise(resolve => this.process.on('exit', code => resolve(code)))
  }

  async waitFor(pattern: RegExp, timeoutMs = 180_000): Promise<RegExpMatchArray> {
    const deadline = Date.now() + timeoutMs
    for (;;) {
      const match = this.output.match(pattern)
      if (match) return match
      if (Date.now() > deadline) throw new Error(`Demo agent never printed ${pattern}:\n${this.output}`)
      await new Promise(resolve => setTimeout(resolve, 250))
    }
  }

  send(line: string) {
    this.process.stdin?.write(`${line}\n`)
    this.process.stdin?.end()
  }

  stop() {
    if (this.process.exitCode === null) this.process.kill()
  }
}

async function signIn(page: Page, key: string) {
  if(await page.getByRole('button',{name:'Sign out'}).isVisible()){
    await page.getByRole('button',{name:'Sign out'}).click()
  }
  if (process.env.E2E_RECORD) await page.getByLabel('API key').pressSequentially(key, { delay: 35 })
  else await page.getByLabel('API key').fill(key)
  await page.getByRole('button', { name: 'Sign in', exact:true }).click()
}

async function api(path: string, key: string) {
  return fetch(`${API}${path}`, { headers: { 'X-ASGP-Key': key } })
}

let demo: DemoAgent | undefined
let sessionId = ''

/**
 * E2E_RECORD: screenshots of the owner flow taken one after another while it runs, for the README
 * GIF (scripts/make_demo_gif.py). Capture pauses while the intent token is on screen, so no
 * credential is ever in a frame. recordFrame marks a checkpoint the GIF holds a little longer.
 */
class Recorder {
  frames = 0
  private running = false
  private loop: Promise<void> = Promise.resolve()
  paused = false
  readonly marks: { frame: number; name: string }[] = []
  readonly dir = test.info().outputPath('frames')

  start(page: Page) {
    mkdirSync(this.dir, { recursive: true })
    this.running = true
    this.loop = (async () => {
      while (this.running) {
        if (!this.paused) {
          const path = join(this.dir, `${String(this.frames).padStart(5, '0')}-${Date.now()}.png`)
          try {
            await page.screenshot({ path, animations: 'allow', caret: 'initial' })
            this.frames += 1
          } catch { /* the page is navigating: take the next one */ }
        }
        await new Promise(resolve => setTimeout(resolve, 40))
      }
    })()
  }

  async stop() {
    this.running = false
    await this.loop
    writeFileSync(join(this.dir, 'marks.json'), JSON.stringify(this.marks, null, 2))
  }
}

let recorder: Recorder | undefined

async function recordFrame(page: Page, name: string) {
  if (!recorder) return
  await page.waitForTimeout(400)  // let the step settle on screen before marking it
  recorder.marks.push({ frame: recorder.frames, name })
}

test.describe.configure({ mode: 'serial' })

test.afterAll(() => demo?.stop())

test.afterEach(async () => {
  const testInfo = test.info()
  if (demo && testInfo.status !== testInfo.expectedStatus) {
    await testInfo.attach('demo-agent-output.txt', { body: demo.output, contentType: 'text/plain' })
  }
})

test('the owner confirms the draft, approves the upload and sees the blocks and a valid audit chain', async ({ page }) => {
  demo = new DemoAgent(DEMO_COMMAND)
  const [, draftId] = await demo.waitFor(/confirm draft ([0-9a-f-]{36})/)

  // Sign in and confirm the agent's draft in Intent Drafts.
  if (process.env.E2E_RECORD) {
    recorder = new Recorder()
    recorder.start(page)
  }
  await page.goto('/intent-drafts')
  await expect(page.getByRole('heading', { name: 'Sign in to ASGP' })).toBeVisible()
  await recordFrame(page, '01-sign-in')
  await signIn(page, USER_KEY)
  const select = page.getByLabel('Draft to review')
  await expect(select.locator(`option[value="${draftId}"]`)).toHaveCount(1)
  await select.selectOption(draftId)
  const details = page.getByRole('region', { name: 'Draft details' })
  await expect(details.getByLabel('Allowed tools')).toHaveValue(/upload/)
  await expect(details.getByLabel('Forbidden tools')).toHaveValue('send_mail')
  await recordFrame(page, '02-review-intent')
  await details.getByRole('button', { name: 'Confirm draft' }).click()
  await expect(details.getByRole('status')).toHaveText('Draft confirmed. Session created.')
  sessionId = (await details.locator('a[href^="/sessions/"]').textContent()) ?? ''
  expect(sessionId).toMatch(/^[0-9a-f-]{36}$/)
  await recordFrame(page, '03-confirmed')

  // Hand the intent token to the agent, as the demo asks. Never recorded.
  if (recorder) recorder.paused = true
  await details.getByText('Show intent token').click()
  const token = await details.getByLabel('Intent token').inputValue()
  expect(token.length).toBeGreaterThan(40)
  demo.send(token)

  // Approve the escalated upload in Approvals.
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('button', { name: /Approvals/ }).click()
  await expect(details).toBeHidden()
  if (recorder) recorder.paused = false
  const card = page.locator('.approval-card', { has: page.getByRole('heading', { name: 'upload' }) })
  await expect(card).toBeVisible({ timeout: 120_000 })
  await expect(card.locator('pre')).toContainText('review.internal')
  const approve = card.getByRole('button', { name: 'Approve once' })
  await expect(approve).toBeEnabled()
  await recordFrame(page, '04-approval')
  await approve.click()
  await expect(page.getByText('Approval queue is clear')).toBeVisible({ timeout: 60_000 })
  await recordFrame(page, '05-approved')

  // The agent finishes its run with every expected decision.
  expect(await demo.exited, demo.output).toBe(0)
  expect(demo.output).toContain('Scripted demo: every expected decision happened.')

  // Command center: the blocks and a valid audit chain.
  const events = await (await api(`/audit/${sessionId}`, USER_KEY)).json() as { outcome: string }[]
  const blocks = events.filter(event => event.outcome === 'BLOCK').length
  expect(blocks).toBeGreaterThanOrEqual(3)
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('button', { name: 'Command center' }).click()
  await page.locator('.live-pill').click()
  const metric = (label: string) => page.locator('.stats-grid article', { hasText: label }).locator('strong')
  // The command center counts the blocks of every session this user owns.
  const owned = await (await api('/sessions', USER_KEY)).json() as { session_id: string }[]
  let allBlocks = 0
  for (const item of owned) {
    const audit = await (await api(`/audit/${item.session_id}`, USER_KEY)).json() as { outcome: string }[]
    allBlocks += audit.filter(event => event.outcome === 'BLOCK').length
  }
  await expect(metric('Audit integrity')).toHaveText('Valid')
  await expect(metric('Blocked actions')).toHaveText(String(allBlocks))
  await expect(page.getByText(/Every audit chain verifies\./)).toBeVisible()
  await recordFrame(page, '06-audited')

  // The session itself: verified chain, the blocks in its decision history.
  await page.goto(`/sessions/${sessionId}`)
  await expect(page.locator('.audit-seal')).toContainText('Verified')
  await expect(page.locator('.session-detail .event .decision.block')).toHaveCount(blocks)
  await recordFrame(page, '07-session-verified')
  await recorder?.stop()

  // The quarantined row must not push the page sideways or squeeze its text (ASGP-111). The demo
  // file raises fewer codes than a real attack can, so the finding is repeated with longer ones.
  const [finding] = await (await api(`/findings/${sessionId}`, USER_KEY)).json() as Record<string, unknown>[]
  const codes = ['INSTRUCTION_OVERRIDE', 'DATA_EXFILTRATION_INSTRUCTION', 'HIDDEN_ACTION_REQUEST']
  await page.route(`**/api/v1/findings/${sessionId}`, route =>
    route.fulfill({ json: codes.map((code, i) => ({ ...finding, finding_id: `long-${i}`, code })) }))
  await page.reload()
  const quarantined = page.locator('.outcome-quarantine').first()
  await expect(quarantined).toContainText('DATA_EXFILTRATION_INSTRUCTION')
  for (const width of [375, 820, 1024, 1180, 1440]) {
    await page.setViewportSize({ width, height: 900 })
    expect(await page.evaluate<number>('document.documentElement.scrollWidth'), `page width at ${width}px`).toBeLessThanOrEqual(width)
    expect((await quarantined.locator('.event-main').boundingBox())?.width, `text width at ${width}px`).toBeGreaterThan(180)
  }
})

test("another user's key sees none of that session", async ({ page }) => {
  expect(sessionId, 'the first test must have run').not.toBe('')
  await page.goto('/')
  await signIn(page, OTHER_KEY)
  await expect(page.locator('.stats-grid article', { hasText: 'Audit integrity' }).locator('strong')).toHaveText('No sessions')
  await expect(page.getByText('No agent sessions yet. Confirm an intent draft to start one.')).toBeVisible()
  await expect(page.locator('body')).not.toContainText(sessionId.slice(0, 8))

  await page.goto(`/sessions/${sessionId}`)
  await expect(page.getByText('No sessions found')).toBeVisible()
  await page.goto('/approvals')
  await expect(page.getByText('Approval queue is clear')).toBeVisible()
  await page.goto('/intent-drafts')
  await expect(page.getByText('No intent drafts have been assigned to you.')).toBeVisible()

  // The API answers 404 to every key but the owner's, admin keys included.
  for (const key of [OTHER_KEY, ADMIN_KEY]) {
    for (const path of [`/sessions/${sessionId}`, `/audit/${sessionId}`, `/risk/${sessionId}`]) {
      expect((await api(path, key)).status, `${path} with another key`).toBe(404)
    }
  }
  expect((await api(`/sessions/${sessionId}`, USER_KEY)).status).toBe(200)
})
