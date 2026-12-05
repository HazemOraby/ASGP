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
    if (answer.status === 204) return new Response(null, { status: 204 })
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

describe('dashboard governance pages', () => {
  it('persists the selected dashboard theme per browser', async () => {
    mockApi()
    localStorage.setItem('asgp.apiKey', KEY)
    render(<App />)
    const selector = await screen.findByRole('combobox', { name: 'Theme' })
    expect(selector).toHaveValue('system')
    await userEvent.selectOptions(selector, 'light')
    expect(localStorage.getItem('asgp.theme')).toBe('light')
    expect(document.documentElement.dataset.theme).toBe('light')
    await userEvent.selectOptions(selector, 'dark')
    expect(localStorage.getItem('asgp.theme')).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })
  const draft = {
    draft_id: 'demo-draft', intent: 'Review quarterly report', summary: 'Read report data',
    status: 'pending', expires_at: '2030-01-01T00:00:00Z', session_id: null,
    allowed_tools: ['read_file'], forbidden_tools: ['write_file'],
    allowed_paths: ['/reports'], allowed_destinations: [], items: [],
  }

  it('submits edited permissions to the selected draft and clears the displayed token', async () => {
    const calls = mockApi(call => {
      if (call.path === '/intents/drafts') return { status: 200, body: [draft] }
      if (call.path === '/intents/drafts/demo-draft/confirm') {
        return { status: 201, body: { session, intent_token: { token: 'test-intent-token', expires_at: draft.expires_at } } }
      }
    })
    localStorage.setItem('asgp.apiKey', KEY)
    render(<App />)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Intent Drafts' }))
    const allowed = await screen.findByLabelText('Allowed paths')
    await user.clear(allowed)
    await user.type(allowed, '/reports/quarterly')
    await user.click(screen.getByRole('button', { name: 'Confirm draft' }))
    expect(await screen.findByText('Draft confirmed. Session created.')).toBeInTheDocument()
    expect(calls).toContainEqual({
      path: '/intents/drafts/demo-draft/confirm', method: 'POST', key: KEY,
      body: { allowed_tools: ['read_file'], forbidden_tools: ['write_file'], allowed_paths: ['/reports/quarterly'], allowed_destinations: [] },
    })
    await user.click(screen.getByText('Show intent token'))
    expect(screen.getByLabelText('Intent token')).toHaveValue('test-intent-token')
    await user.click(screen.getByRole('button', { name: 'Hide and clear token' }))
    expect(screen.queryByDisplayValue('test-intent-token')).not.toBeInTheDocument()
    expect(Object.values(localStorage)).not.toContain('test-intent-token')
  })

  it('rejects a draft without sending edits', async () => {
    const calls = mockApi(call => {
      if (call.path === '/intents/drafts') return { status: 200, body: [draft] }
      if (call.path === '/intents/drafts/demo-draft/reject') return { status: 200, body: { ...draft, status: 'rejected' } }
    })
    localStorage.setItem('asgp.apiKey', KEY)
    window.history.pushState({}, '', '/intent-drafts')
    render(<App />)
    await userEvent.click(await screen.findByRole('button', { name: 'Reject draft' }))
    expect(await screen.findByText('Draft rejected.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Confirm draft' })).not.toBeInTheDocument()
    expect(calls).toContainEqual({ path: '/intents/drafts/demo-draft/reject', method: 'POST', key: KEY, body: undefined })
  })

  it('lists global rules and submits a deny rule and a pre-approval with personal scope', async () => {
    const globalRule = {
      policy_id: 'global', owner: null, name: 'GLOBAL_RULE', effect: 'deny',
      tool_name: null, enabled: true, rules: [], expires_at: null, destination_pattern: null,
    }
    const calls = mockApi(call => {
      if (call.path === '/policies') return { status: 200, body: [globalRule] }
      if (call.path === '/tools') return { status: 200, body: [
        { name: 'send_email', preapprovable: true }, { name: 'delete_file', preapprovable: false },
      ] }
      if (call.path === '/policies?scope=own' && call.method === 'POST') {
        const input = call.body as Record<string, unknown>
        return { status: 201, body: { ...globalRule, ...input, policy_id: input.name, owner: 'alice' } }
      }
    })
    localStorage.setItem('asgp.apiKey', KEY)
    window.history.pushState({}, '', '/policies')
    render(<App />)
    const user = userEvent.setup()
    expect(await screen.findByText('GLOBAL_RULE')).toBeInTheDocument()
    await user.type(screen.getByLabelText('Rule name'), 'DENY_EXTERNAL')
    await user.type(screen.getByLabelText('Field'), 'destination')
    await user.type(screen.getByLabelText('Value'), '"external"')
    await user.click(screen.getByRole('button', { name: 'Create deny policy' }))
    expect(await screen.findByText('Created DENY_EXTERNAL.')).toBeInTheDocument()
    await user.selectOptions(screen.getByLabelText('Rule type'), 'preapprove')
    expect(screen.queryByRole('option', { name: 'delete_file' })).not.toBeInTheDocument()
    await user.type(screen.getByLabelText('Rule name'), 'APPROVE_EMAIL')
    await user.selectOptions(screen.getByLabelText('Pre-approvable tool'), 'send_email')
    await user.type(screen.getByLabelText('Destination pattern'), '*@example.org')
    const expiry = new Date(Date.now() + 3600_000)
    const localExpiry = new Date(+expiry - expiry.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
    await user.type(screen.getByLabelText('Expires (local time)'), localExpiry)
    await user.click(screen.getByRole('button', { name: 'Create pre-approval' }))
    expect(await screen.findByText('Created APPROVE_EMAIL.')).toBeInTheDocument()
    expect(calls.filter(call => call.method === 'POST' && call.path.startsWith('/policies'))).toEqual([
      { path: '/policies?scope=own', method: 'POST', key: KEY, body: {
        name: 'DENY_EXTERNAL', effect: 'deny', tool_name: null, rules: [{ field: 'destination', operator: 'equals', value: 'external' }],
      } },
      { path: '/policies?scope=own', method: 'POST', key: KEY, body: {
        name: 'APPROVE_EMAIL', effect: 'preapprove', tool_name: 'send_email', destination_pattern: '*@example.org',
        expires_at: new Date(localExpiry).toISOString(),
      } },
    ])
  })

  it('disables and deletes only the caller\'s own rules, deleting after a second click', async () => {
    const own = {
      policy_id: 'own-1', owner: 'alice', name: 'MY_RULE', effect: 'deny',
      tool_name: null, enabled: true, rules: [], expires_at: null, destination_pattern: null,
    }
    const globalRule = { ...own, policy_id: 'global', owner: null, name: 'GLOBAL_RULE' }
    const calls = mockApi(call => {
      if (call.path === '/policies') return { status: 200, body: [globalRule, own] }
      if (call.path === '/tools') return { status: 200, body: [] }
      if (call.path === '/policies/own-1/disable') return { status: 200, body: { ...own, enabled: false } }
      if (call.path === '/policies/own-1' && call.method === 'DELETE') return { status: 204, body: null }
    })
    localStorage.setItem('asgp.apiKey', KEY)
    window.history.pushState({}, '', '/policies')
    render(<App />)
    const user = userEvent.setup()
    expect(await screen.findByText('MY_RULE')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Disable GLOBAL_RULE' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete GLOBAL_RULE' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Disable MY_RULE' }))
    expect(await screen.findByText('Disabled')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Disable MY_RULE' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Delete MY_RULE' }))
    expect(calls.some(call => call.method === 'DELETE')).toBe(false)
    await user.click(screen.getByRole('button', { name: 'Confirm delete MY_RULE' }))
    await waitFor(() => expect(screen.queryByText('MY_RULE')).not.toBeInTheDocument())
    expect(calls.filter(call => call.method !== 'GET' && call.path.startsWith('/policies/')).map(call => [call.method, call.path, call.key])).toEqual([
      ['PUT', '/policies/own-1/disable', KEY],
      ['DELETE', '/policies/own-1', KEY],
    ])
  })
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
