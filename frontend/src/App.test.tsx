import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import { APPROVAL_ID, SESSION_ID, approval, escalation, session, verification } from './test/fixtures'

type Call = { path: string; method: string; key: string | null; body: unknown }
type Handler = (call: Call) => { status: number; body: unknown } | undefined

const API = 'http://127.0.0.1:8000/api/v1'
const KEY = 'alice-key-0123456789abcdef'

/** A fake ASGP API: records every call and answers like the backend for one pending approval. */
function mockApi(override?: Handler) {
  const calls: Call[] = []
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    if (!url.startsWith(API)) return new Response('not found', { status: 404 }) // evaluation report
    const headers = new Headers(init?.headers)
    const call: Call = {
      path: url.slice(API.length),
      method: init?.method ?? 'GET',
      key: headers.get('X-ASGP-Key'),
      body: init?.body ? JSON.parse(String(init.body)) : undefined,
    }
    calls.push(call)
    const answer = override?.(call) ?? defaultAnswer(call)
    return new Response(JSON.stringify(answer.body), {
      status: answer.status,
      headers: { 'Content-Type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', fetchMock)
  return calls
}

function defaultAnswer(call: Call): { status: number; body: unknown } {
  if (call.key !== KEY) return { status: 401, body: { detail: 'Missing or invalid API key' } }
  const routes: Record<string, unknown> = {
    '/sessions': [session],
    '/approvals': [approval],
    '/metrics/pipeline': { decision_count: 1 },
    [`/audit/${SESSION_ID}`]: [escalation],
    [`/audit/${SESSION_ID}/verify`]: verification,
    [`/risk/${SESSION_ID}`]: [],
    [`/findings/${SESSION_ID}`]: [],
    [`/approvals/${APPROVAL_ID}/resolve`]: { ...approval, status: 'approved' },
  }
  return call.path in routes ? { status: 200, body: routes[call.path] } : { status: 404, body: { detail: 'Not found' } }
}

function openApprovals(key: string | null = KEY) {
  if (key) localStorage.setItem('asgp.apiKey', key)
  window.history.pushState({}, '', '/approvals')
  return render(<App />)
}

beforeEach(() => {
  vi.unstubAllGlobals()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('API key and unauthorized answers', () => {
  it('shows the unauthorized answer and fails closed without a key', async () => {
    const calls = mockApi()
    openApprovals(null)

    expect(await screen.findByText('Live data unavailable')).toBeInTheDocument()
    expect(screen.getByText(/Missing or invalid API key/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /approve once/i })).not.toBeInTheDocument()
    expect(calls.every((call) => call.key === null)).toBe(true)
  })

  it('sends the saved key on every call once the user enters it', async () => {
    const calls = mockApi()
    openApprovals(null)
    await screen.findByText('Live data unavailable')

    await userEvent.type(screen.getByLabelText('Dashboard API key'), KEY)
    await userEvent.click(screen.getByRole('button', { name: 'Save key' }))

    expect(await screen.findByRole('button', { name: /approve once/i })).toBeEnabled()
    expect(localStorage.getItem('asgp.apiKey')).toBe(KEY)
    const afterSave = calls.slice(calls.findIndex((call) => call.key === KEY))
    expect(afterSave.length).toBeGreaterThan(0)
    expect(afterSave.every((call) => call.key === KEY)).toBe(true)
  })
})

describe('Approvals page', () => {
  it('approves the exact approval through the API', async () => {
    const calls = mockApi()
    openApprovals()

    await userEvent.click(await screen.findByRole('button', { name: /approve once/i }))

    await waitFor(() =>
      expect(calls).toContainEqual({
        path: `/approvals/${APPROVAL_ID}/resolve`,
        method: 'POST',
        key: KEY,
        body: { resolution: 'approved' },
      }),
    )
  })

  it('rejects through the API', async () => {
    const calls = mockApi()
    openApprovals()

    await userEvent.click(await screen.findByRole('button', { name: /reject/i }))

    await waitFor(() =>
      expect(calls).toContainEqual(
        expect.objectContaining({ path: `/approvals/${APPROVAL_ID}/resolve`, body: { resolution: 'rejected' } }),
      ),
    )
  })

  it('reports an approval that expired before the decision', async () => {
    mockApi((call) =>
      call.path.endsWith('/resolve') ? { status: 409, body: { detail: 'Approval is no longer pending' } } : undefined,
    )
    openApprovals()

    await userEvent.click(await screen.findByRole('button', { name: /approve once/i }))

    expect(await screen.findByText(/Approval is no longer pending/)).toBeInTheDocument()
  })

  it('keeps Approve disabled when the audit details fail to load', async () => {
    mockApi((call) => (call.path === `/audit/${SESSION_ID}` ? { status: 200, body: [] } : undefined))
    openApprovals()

    expect(await screen.findByText(/Approval is disabled until they can be reviewed/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /approve once/i })).toBeDisabled()
  })

  it('refreshes the approval queue every 5 seconds while approvals are pending', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const calls = mockApi()
    openApprovals()
    await screen.findByRole('button', { name: /approve once/i })
    const before = calls.filter((call) => call.path === '/approvals').length

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000)
    })
    const after = calls.filter((call) => call.path === '/approvals').length
    expect(after).toBe(before + 1)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000)
    })
    expect(calls.filter((call) => call.path === '/approvals').length).toBe(before + 2)
  })
})
