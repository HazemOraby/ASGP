import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import App from './App'
import { APPROVAL_ID, SESSION_ID, approval, escalation, session, verification } from './test/fixtures'

type Call = { path: string; method: string; key: string | null; body: unknown }
type Handler = (call: Call) => { status: number; body: unknown } | undefined

const API = '/api/v1'
let signedIn = true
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
  if(call.path==='/auth/session'){
    if(call.method==='POST'){signedIn=true;return {status:200,body:{name:'alice'}}}
    if(call.method==='DELETE'){signedIn=false;return {status:204,body:null}}
    return {status:signedIn?200:401,body:signedIn?{name:'alice'}:{detail:'Sign in required'}}
  }
  if (!signedIn) return { status: 401, body: { detail: 'Missing or invalid API key' } }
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
  signedIn=Boolean(key)
  window.history.pushState({}, '', '/approvals')
  return render(<App />)
}

beforeEach(() => {
  vi.unstubAllGlobals()
  signedIn=true
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  signedIn=true
})

describe('dashboard governance pages', () => {
  it('shows a quarantined tool output in the session and on the command center (ASGP-98)', async () => {
    const quarantine = { finding_id: 'f-1', kind: 'prompt_injection', code: 'INSTRUCTION_OVERRIDE', severity: 'high', confidence: 0.5, evidence: 'Matched the instruction_override detector; raw content omitted.', risk_delta: 45, source: 'tool:read_email', created_at: new Date().toISOString() }
    mockApi(call => call.path === `/findings/${SESSION_ID}` ? { status: 200, body: [quarantine, { ...quarantine, finding_id: 'f-2', code: 'HIDDEN_ACTION_REQUEST' }] } : undefined)
    window.history.pushState({}, '', '/')
    const view = render(<App />)
    expect(await screen.findByText(/1 tool output was quarantined before the agent could read it\./)).toBeInTheDocument()
    view.unmount()
    window.history.pushState({}, '', `/sessions/${SESSION_ID}`)
    render(<App />)
    expect(await screen.findByText('Quarantined')).toBeInTheDocument()
    // A withheld output is not a blocked call: the e2e counts `.decision.block` (ASGP-102).
    expect(screen.getByText('Quarantined')).not.toHaveClass('block')
    expect(screen.getByText('INSTRUCTION_OVERRIDE, HIDDEN_ACTION_REQUEST')).toBeInTheDocument()
    expect(screen.getByText(/ASGP withheld this tool's output from the agent\./)).toBeInTheDocument()
  })
  it('states only what it knows on the command center (ASGP-95)', async () => {
    mockApi()
    window.history.pushState({}, '', '/')
    render(<App />)
    // The pending approval is the first thing on the page, with a way to act on it.
    expect(await screen.findByRole('region', { name: 'Waiting for you' })).toHaveTextContent('1 call is waiting for your decision.')
    expect(screen.getByText('1 decision across 1 session. Every audit chain verifies.')).toBeInTheDocument()
    // The status reports reachability, never claims about controls it cannot see.
    expect(await screen.findByText('API reachable')).toBeInTheDocument()
    expect(screen.queryByText(/All controls active|Gateway connected/)).not.toBeInTheDocument()
    // Decisions read in plain language.
    expect(screen.getByText("The call's own risk score, from the tool's sensitivity and any signals, reached the level that needs a person.")).toBeInTheDocument()
    // ASGP-96: each row shows the call's own score next to the session risk.
    expect(screen.getByText('Call 45')).toBeInTheDocument()
    expect(screen.getByText('Session 10→35')).toBeInTheDocument()
  })
  it('says the API is unreachable and keeps the last data time', async () => {
    let fail = false
    mockApi(call => fail && call.path !== '/auth/session' ? { status: 503, body: { detail: 'Service unavailable' } } : undefined)
    window.history.pushState({}, '', '/')
    render(<App />)
    await screen.findByText('API reachable')
    fail = true
    await userEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    expect(await screen.findByText('API unreachable')).toBeInTheDocument()
    expect(screen.getByRole('alert')).toHaveTextContent("The dashboard can't reach the ASGP API.")
    expect(screen.getByRole('alert')).toHaveTextContent('Protected agents fail closed if the API is unavailable.')
    expect(screen.getByRole('alert')).not.toHaveTextContent('still checked by the API itself')
    expect(screen.getByText(/^Last data/)).toBeInTheDocument()
  })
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
    await user.click(await screen.findByRole('button', { name: 'Intent drafts' }))
    const allowed = await screen.findByLabelText('Allowed paths')
    await user.clear(allowed)
    await user.type(allowed, '/reports/quarterly')
    await user.click(screen.getByRole('button', { name: 'Confirm draft' }))
    expect(await screen.findByText('Draft confirmed. Session created.')).toBeInTheDocument()
    expect(calls).toContainEqual({
      path: '/intents/drafts/demo-draft/confirm', method: 'POST', key: null,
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
    expect(calls).toContainEqual({ path: '/intents/drafts/demo-draft/reject', method: 'POST', key: null, body: undefined })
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
      { path: '/policies?scope=own', method: 'POST', key: null, body: {
        name: 'DENY_EXTERNAL', effect: 'deny', tool_name: null, rules: [{ field: 'destination', operator: 'equals', value: 'external' }],
      } },
      { path: '/policies?scope=own', method: 'POST', key: null, body: {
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
      ['PUT', '/policies/own-1/disable', null],
      ['DELETE', '/policies/own-1', null],
    ])
  })
})

describe('browser sign-in', () => {
  it('shows sign-in without fetching owner data and clears legacy storage', async () => {
    const calls=mockApi()
    localStorage.setItem('asgp.apiKey',KEY)
    sessionStorage.setItem('asgp.apiKey',KEY)
    openApprovals(null)
    expect(await screen.findByRole('heading',{name:'Sign in to ASGP'})).toBeInTheDocument()
    expect(calls.some(c=>c.path==='/sessions')).toBe(false)
    expect(localStorage.getItem('asgp.apiKey')).toBeNull()
    expect(sessionStorage.getItem('asgp.apiKey')).toBeNull()
  })
  it('styles the sign-in form controls (ASGP-89)', async () => {
    mockApi()
    openApprovals(null)
    const input=await screen.findByLabelText('API key')
    const button=screen.getByRole('button',{name:'Sign in'})
    expect(input.closest('form')).toHaveClass('signin-form')
    expect(input.closest('.signin-card')).toBeInTheDocument()
    // The control is not left as a bare, unstyled element: it lives inside the styled form.
    expect(button.closest('form')).toHaveClass('signin-form')
  })
  it('exchanges a key, uses cookies, names the account and revokes on sign out', async () => {
    const calls=mockApi()
    openApprovals(null)
    await userEvent.type(await screen.findByLabelText('API key'),KEY)
    await userEvent.click(screen.getByRole('button',{name:'Sign in'}))
    expect(await screen.findByRole('button',{name:/approve once/i})).toBeEnabled()
    expect(screen.queryByLabelText('API key')).not.toBeInTheDocument()
    expect(calls).toContainEqual({path:'/auth/session',method:'POST',key:null,body:{key:KEY}})
    expect(calls.every(c=>c.key===null)).toBe(true)
    for(const [,init] of vi.mocked(fetch).mock.calls){
      if(init){expect(init.credentials).toBe('include');expect(new Headers(init.headers).get('X-ASGP-Browser')).toBe('1')}
    }
    expect(localStorage.getItem('asgp.apiKey')).toBeNull()
    // The sidebar names the signed-in account; there is one way out, and it ends the server session.
    expect(screen.getByText('Signed in as')).toBeInTheDocument()
    expect(screen.getByText('alice')).toBeInTheDocument()
    expect(screen.queryByRole('button',{name:'Change key'})).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button',{name:'Sign out'}))
    expect(await screen.findByRole('heading',{name:'Sign in to ASGP'})).toBeInTheDocument()
    expect(calls.some(c=>c.path==='/auth/session'&&c.method==='DELETE')).toBe(true)
  })
})

describe('session errors',()=>{
  it('keeps rejected credentials on the sign-in screen',async()=>{
    mockApi(c=>c.path==='/auth/session'&&c.method==='POST'?{status:401,body:{detail:'Invalid dashboard credentials'}}:undefined)
    openApprovals(null)
    await userEvent.type(await screen.findByLabelText('API key'),KEY)
    await userEvent.click(screen.getByRole('button',{name:'Sign in'}))
    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid dashboard credentials')
    expect(screen.getByLabelText('API key')).toHaveValue('')
  })
  it('returns to sign-in after server revocation',async()=>{
    mockApi()
    openApprovals()
    await screen.findByText('Signed in as')
    act(()=>window.dispatchEvent(new Event('asgp-signed-out')))
    expect(await screen.findByRole('heading',{name:'Sign in to ASGP'})).toBeInTheDocument()
  })
  it('shows an API-unreachable alert on reload when session check fails with 502 (ASGP-107)',async()=>{
    let down=true
    mockApi(c=>c.path==='/auth/session'&&c.method==='GET'&&down?{status:502,body:{detail:'Bad gateway'}}:undefined)
    render(<App />)
    const alert=await screen.findByRole('alert')
    expect(alert).toHaveTextContent("The dashboard can't reach the ASGP API.")
    down=false
    await userEvent.click(screen.getByRole('button',{name:'Try again'}))
    expect(await screen.findByText('Signed in as')).toBeInTheDocument()
  })
  it('clears the unreachable banner when submitting a wrong key after the API recovers (ASGP-107)',async()=>{
    let down=true
    mockApi(c=>{
      if(c.path==='/auth/session'&&c.method==='GET'&&down) return {status:502,body:{detail:'Bad gateway'}}
      if(c.path==='/auth/session'&&c.method==='POST') return {status:401,body:{detail:'Invalid dashboard credentials'}}
    })
    render(<App />)
    expect(await screen.findByRole('alert')).toHaveTextContent("The dashboard can't reach the ASGP API.")
    down=false
    await userEvent.type(screen.getByLabelText('API key'),'wrong-key-123456')
    await userEvent.click(screen.getByRole('button',{name:'Sign in'}))
    await waitFor(()=>expect(screen.getAllByRole('alert')).toHaveLength(1))
    expect(screen.getByRole('alert')).toHaveTextContent('Invalid dashboard credentials')
    expect(screen.queryByText("The dashboard can't reach the ASGP API.")).not.toBeInTheDocument()
  })
  it('shows a single alert when submitting a key while the API is down (ASGP-107)',async()=>{
    mockApi(c=>c.path==='/auth/session'?{status:502,body:{detail:'Bad gateway'}}:undefined)
    render(<App />)
    expect(await screen.findByRole('alert')).toHaveTextContent("The dashboard can't reach the ASGP API.")
    await userEvent.type(screen.getByLabelText('API key'),KEY)
    await userEvent.click(screen.getByRole('button',{name:'Sign in'}))
    await waitFor(()=>expect(screen.getAllByRole('alert')).toHaveLength(1))
    expect(screen.getByRole('alert')).toHaveTextContent("The dashboard can't reach the ASGP API.")
  })
  it.each([
    [403,'Forbidden'],
    [429,'Too many requests'],
  ])('shows the API message for HTTP %i instead of unreachable (ASGP-107)',async(status,detail)=>{
    mockApi(c=>c.path==='/auth/session'&&c.method==='GET'?{status,body:{detail}}:undefined)
    render(<App />)
    const alert=await screen.findByRole('alert')
    expect(alert).toHaveTextContent(detail)
    expect(alert).not.toHaveTextContent("The dashboard can't reach the ASGP API.")
  })
  it('does not show an API-unreachable alert on normal 401 unauthenticated reload (ASGP-107)',async()=>{
    mockApi()
    openApprovals(null)
    expect(await screen.findByRole('heading',{name:'Sign in to ASGP'})).toBeInTheDocument()
    expect(screen.queryByText("The dashboard can't reach the ASGP API.")).not.toBeInTheDocument()
  })
  it('preserves a typed API key when clicking Try again (ASGP-107)',async()=>{
    mockApi(c=>c.path==='/auth/session'&&c.method==='GET'?{status:502,body:{detail:'Bad gateway'}}:undefined)
    render(<App />)
    const input=await screen.findByLabelText('API key')
    await userEvent.type(input,'typed-before-retry')
    await userEvent.click(screen.getByRole('button',{name:'Try again'}))
    await waitFor(()=>expect(screen.getByRole('button',{name:'Try again'})).toBeEnabled())
    expect(screen.getByLabelText('API key')).toHaveValue('typed-before-retry')
  })
  it('disables Sign in while Try again is in flight to avoid a late 401 race (ASGP-107)',async()=>{
    let releaseRetry: (()=>void)|undefined
    let attempt=0
    const fetchMock=vi.fn(async(input:RequestInfo|URL,init?:RequestInit)=>{
      const url=String(input)
      if(!url.startsWith(API)) return new Response('not found',{status:404})
      if(url.endsWith('/auth/session')&&(init?.method??'GET')==='GET'){
        attempt+=1
        if(attempt===2) await new Promise<void>(resolve=>{releaseRetry=resolve})
        return new Response(JSON.stringify({detail:'Bad gateway'}),{status:502,headers:{'Content-Type':'application/json'}})
      }
      return new Response(JSON.stringify({name:'alice'}),{status:200,headers:{'Content-Type':'application/json'}})
    })
    vi.stubGlobal('fetch',fetchMock)
    render(<App />)
    await screen.findByRole('alert')
    const user=userEvent.setup()
    await user.type(screen.getByLabelText('API key'),KEY)
    await user.click(screen.getByRole('button',{name:'Try again'}))
    expect(screen.getByRole('button',{name:'Sign in'})).toBeDisabled()
    expect(screen.getByRole('button',{name:'Checking…'})).toBeDisabled()
    expect(fetchMock.mock.calls.some(([,init])=>init?.method==='POST')).toBe(false)
    await act(async()=>{releaseRetry?.()})
    await waitFor(()=>expect(screen.getByRole('button',{name:'Sign in'})).toBeEnabled())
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
        key: null,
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
