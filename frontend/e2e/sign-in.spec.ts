import { test, expect } from '@playwright/test'

test('browser sign-in persists, changes owner and revokes old cookies on logout', async ({ page, browser }, info) => {
  const owner = process.env.E2E_USER_KEY ?? 'dev-user-key-change-me'
  const other = process.env.E2E_OTHER_USER_KEY ?? 'dev-other-key-change-me'
  const frames: string[] = []
  const capture = async (name: string) => {
    const path = info.outputPath(name + '.png')
    await page.screenshot({ path })
    frames.push(path)
  }
  await page.goto('/')
  await expect(page.getByRole('heading', { name: 'Sign in to ASGP' })).toBeVisible()
  await capture('01-sign-in')
  await page.getByLabel('API key').fill('invalid-test-key-000000')
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Invalid dashboard credentials')
  await page.getByLabel('API key').fill(owner)
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page.getByText('Account', { exact: true })).toBeVisible()
  await expect(page.getByLabel('API key')).toHaveCount(0)
  await capture('02-signed-in')
  const secure = page.url().startsWith('https:')
  const cookieName = secure ? '__Host-asgp-session' : 'asgp-session'
  const cookie = (await page.context().cookies()).find(c => c.name === cookieName)!
  expect(cookie).toBeTruthy()
  expect(cookie.httpOnly).toBe(true)
  expect(cookie.secure).toBe(secure)
  expect(cookie.sameSite).toBe('Strict')
  expect(cookie.expires * 1000).toBeGreaterThan(Date.now())
  const stores = await page.evaluate("JSON.stringify([Object.values(localStorage),Object.values(sessionStorage)])") as string
  expect(stores).not.toContain(owner)
  await page.reload()
  await expect(page.getByText('Account', { exact: true })).toBeVisible()
  await page.getByText('Account', { exact: true }).click()
  await page.getByRole('button', { name: 'Change key' }).click()
  await expect(page.getByRole('heading', { name: 'Sign in to ASGP' })).toBeVisible()
  const stale = await browser.newContext()
  await stale.addCookies([cookie])
  const stalePage = await stale.newPage()
  await stalePage.goto('/')
  await expect(stalePage.getByRole('heading', { name: 'Sign in to ASGP' })).toBeVisible()
  await stale.close()
  await page.getByLabel('API key').fill(other)
  await page.getByRole('button', { name: 'Sign in', exact: true }).click()
  await expect(page.getByText('Account', { exact: true })).toBeVisible()
  await page.getByText('Account', { exact: true }).click()
  await capture('03-account-menu')
  const changed = (await page.context().cookies()).find(c => c.name === cookieName)!
  expect(changed.value).not.toBe(cookie.value)
  await page.getByRole('button', { name: 'Sign out' }).click()
  await expect(page.getByRole('heading', { name: 'Sign in to ASGP' })).toBeVisible()
  await capture('04-signed-out')
  await page.context().addCookies([changed])
  await page.reload()
  await expect(page.getByRole('heading', { name: 'Sign in to ASGP' })).toBeVisible()
  await info.attach('recorded-frames.json', { body: JSON.stringify(frames), contentType: 'application/json' })
})
