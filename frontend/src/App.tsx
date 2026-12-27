import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { ChevronRight, Menu, RefreshCw, TriangleAlert, X } from 'lucide-react'
import { ApiError, api, clearLegacyKeys } from './api'
import type { Approval, ApprovalAction, AuditEvent, AuditVerification, EvaluationReport, Finding, PipelineMetrics, RiskChange, Session } from './types'
import { ApprovalPage } from './ApprovalPage'
import { IntentDraftsPage } from './IntentDraftsPage'
import { PoliciesPage } from './PoliciesPage'
import { ResearchPage } from './ResearchPage'
import { reasonText } from './reasons'
import './dashboard.css'

type View = 'overview' | 'sessions' | 'approvals' | 'drafts' | 'policies' | 'research'
type Theme = 'system' | 'light' | 'dark'
const routes: Record<View, string> = { overview: '/', sessions: '/sessions', approvals: '/approvals', drafts: '/intent-drafts', policies: '/policies', research: '/research' }
const titles: Record<View, string> = {
  overview: 'Command center', sessions: 'Agent sessions', approvals: 'Approvals',
  drafts: 'Intent drafts', policies: 'Policies and pre-approvals', research: 'Research evaluation',
}
const ledes: Partial<Record<View, string>> = {
  sessions: 'Each session is one task a person confirmed and signed. Every tool call is checked against it.',
  approvals: 'Calls ASGP paused for a person. An approval covers this exact call once; changed arguments need a new decision.',
  drafts: 'Permissions proposed for a task. Confirming one signs the intent and creates a session.',
  policies: 'Deny rules and the pre-approvals you allow for your own sessions.',
  research: 'Results of the reproducible evaluation run, on the controlled dataset only.',
}
function currentRoute(): { view: View; session: string; event: string } {
  const parts = window.location.pathname.split('/').filter(Boolean)
  const view = (Object.keys(routes) as View[]).find(name => routes[name] === `/${parts[0] ?? ''}`) ?? 'overview'
  return { view, session: view === 'sessions' ? parts[1] || '' : '', event: parts[0] === 'events' ? parts[1] || '' : '' }
}
const label = (value: string) => { const words = value.toLowerCase().replaceAll('_', ' '); return words.charAt(0).toUpperCase() + words.slice(1) }
const short = (value: string, n = 8) => value.slice(0, n)
const timeAgo = (date: string) => {
  const seconds = Math.max(0, Math.floor((Date.now() - new Date(date).getTime()) / 1000))
  if (seconds < 60) return `${seconds}s ago`
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`
  return `${Math.floor(seconds / 86400)}d ago`
}
const riskLevel = (score: number) => score > 69 ? 'high' : score > 39 ? 'medium' : 'low'
const outcomeWord: Record<AuditEvent['outcome'], string> = { ALLOW: 'Allowed', BLOCK: 'Blocked', ESCALATE: 'Escalated' }
// A quarantined tool output, recorded as findings that share a source and a time (ASGP-98).
interface Quarantine { key: string; source: string; created_at: string; codes: string[] }
function quarantines(findings: Finding[]): Quarantine[] {
  const groups = new Map<string, Quarantine>()
  findings.filter(f => f.source && f.created_at).forEach(f => {
    const key = `${f.source}|${f.created_at}`
    const group = groups.get(key) ?? { key, source: f.source as string, created_at: f.created_at as string, codes: [] }
    if (!group.codes.includes(f.code)) group.codes.push(f.code)
    groups.set(key, group)
  })
  return [...groups.values()]
}
const sourceName = (source: string) => source.includes(':') ? source.slice(source.indexOf(':') + 1) : source

interface Snapshot { sessions: Session[]; approvals: Approval[]; events: AuditEvent[]; risk: Record<string, RiskChange[]>; findings: Record<string, Finding[]>; verification: Record<string, AuditVerification>; metrics: PipelineMetrics }
const empty: Snapshot = { sessions: [], approvals: [], events: [], risk: {}, findings: {}, verification: {}, metrics: {} }

interface Account { name: string; signOut: () => Promise<void> }
const AccountContext = createContext<Account>({ name: '', signOut: async () => {} })

function BrandMark() {
  return <img className="brand-logo" src="/asgp-logo.png" alt="ASGP logo" width="34" height="34" />
}

function App() {
  const [theme, setTheme] = useState<Theme>(() => { const saved = localStorage.getItem('asgp.theme'); return saved === 'light' || saved === 'dark' ? saved : 'system' })
  useEffect(() => { if (theme === 'system') document.documentElement.removeAttribute('data-theme'); else document.documentElement.dataset.theme = theme; localStorage.setItem('asgp.theme', theme) }, [theme])
  const [view, setView] = useState<View>(() => currentRoute().view)
  const [data, setData] = useState<Snapshot>(empty)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [updated, setUpdated] = useState<Date | null>(null)
  const [selectedSession, setSelectedSession] = useState<string>(() => currentRoute().session)
  const [selectedEvent, setSelectedEvent] = useState<AuditEvent | null>(null)
  const [busy, setBusy] = useState('')
  const [menu, setMenu] = useState(false)
  const [evaluation, setEvaluation] = useState<EvaluationReport | null>(null)
  const [details, setDetails] = useState<Record<string, ApprovalAction>>({})
  const account = useContext(AccountContext)
  const load = useCallback(async (silent = false) => {
    if (!silent) setLoading(true)
    try {
      const [sessions, approvals, metrics] = await Promise.all([api.sessions(), api.approvals(), api.metrics()])
      const perSession = await Promise.all(sessions.map(async session => {
        const [events, risk, findings, verification] = await Promise.all([api.audit(session.session_id), api.risk(session.session_id), api.findings(session.session_id), api.verifyAudit(session.session_id)])
        return { session: session.session_id, events, risk, findings, verification }
      }))
      const snapshot: Snapshot = { sessions, approvals, metrics, events: perSession.flatMap(x => x.events).sort((a, b) => +new Date(b.created_at) - +new Date(a.created_at)), risk: {}, findings: {}, verification: {} }
      perSession.forEach(x => { snapshot.risk[x.session] = x.risk; snapshot.findings[x.session] = x.findings; snapshot.verification[x.session] = x.verification })
      setData(snapshot); setError(''); setUpdated(new Date())
      setSelectedSession(current => current || sessions[0]?.session_id || '')
    } catch (err) { setError(err instanceof Error ? err.message : 'The dashboard could not reach the ASGP API') } finally { setLoading(false) }
  }, [])
  // oxlint-disable-next-line react/set-state-in-effect -- initial fetch synchronizes external API state
  useEffect(() => { void load(true); const onFocus = () => void load(true); const onVisible = () => { if (!document.hidden) void load(true) }; window.addEventListener('focus', onFocus); document.addEventListener('visibilitychange', onVisible); const timer = window.setInterval(() => { if (!document.hidden) void load(true) }, 30000); return () => { window.clearInterval(timer); window.removeEventListener('focus', onFocus); document.removeEventListener('visibilitychange', onVisible) } }, [load])
  useEffect(() => {
    if (view !== 'approvals' && data.approvals.length === 0) return
    let cancelled = false
    const refreshApprovals = async () => {
      if (document.hidden) return
      try {
        const approvals = await api.approvals()
        if (cancelled) return
        const missing = [...new Set(approvals.filter(approval => !data.events.some(event => event.action_id === approval.action_id && event.session_id === approval.session_id && event.outcome === 'ESCALATE')).map(approval => approval.session_id))]
        // A session of another user (the viewer is their backup approver, ASGP-85) has no
        // readable audit: fetch only the escalated call behind each of its approvals.
        const audit = await Promise.all(missing.map(id => api.audit(id).catch(() => [] as AuditEvent[])))
        const seen = [...data.events, ...audit.flat()]
        const unseen = approvals.filter(approval => !seen.some(event => event.action_id === approval.action_id && event.session_id === approval.session_id && event.outcome === 'ESCALATE'))
        const actions = await Promise.all(unseen.map(approval => api.approvalAction(approval.approval_id).catch(() => null)))
        if (cancelled) return
        setDetails(Object.fromEntries(actions.filter((item): item is ApprovalAction => item !== null).map(item => [item.approval_id, item])))
        setData(current => ({ ...current, approvals, events: missing.length ? [...current.events.filter(event => !missing.includes(event.session_id)), ...audit.flat()].sort((a, b) => +new Date(b.created_at) - +new Date(a.created_at)) : current.events }))
      } catch (err) { if (!cancelled) setError(err instanceof Error ? err.message : 'The approval queue could not be refreshed') }
    }
    const timer = window.setInterval(() => void refreshApprovals(), 5000)
    return () => { cancelled = true; window.clearInterval(timer) }
  }, [view, data.approvals.length, data.events])
  useEffect(() => { const onPop = () => { const route = currentRoute(); setView(route.view); setSelectedSession(route.session); setSelectedEvent(data.events.find(e => e.event_id === route.event) || null) }; window.addEventListener('popstate', onPop); return () => window.removeEventListener('popstate', onPop) }, [data.events])
  useEffect(() => { fetch('/evaluation-results.json').then(response => response.ok ? response.json() : Promise.reject(new Error('Evaluation report unavailable'))).then(result => setEvaluation(result as EvaluationReport)).catch(() => setEvaluation(null)) }, [])
  const resolve = async (approval: Approval, resolution: 'approved' | 'rejected') => { setBusy(approval.approval_id); try { await api.resolveApproval(approval.approval_id, resolution); await load(true) } catch (err) { setError(err instanceof Error ? err.message : 'The approval could not be resolved') } finally { setBusy('') } }
  const pending = data.approvals.length
  const nav = (next: View) => { window.history.pushState({}, '', routes[next]); setView(next); setSelectedEvent(null); setMenu(false) }
  const chooseSession = (id: string) => { window.history.pushState({}, '', `/sessions/${encodeURIComponent(id)}`); setSelectedSession(id) }
  const chooseEvent = (event: AuditEvent) => { window.history.pushState({}, '', `/events/${encodeURIComponent(event.event_id)}`); setSelectedEvent(event) }
  const closeEvent = () => { window.history.pushState({}, '', routes[view]); setSelectedEvent(null) }
  const routeEvent = data.events.find(e => e.event_id === currentRoute().event)
  const shownEvent = selectedEvent || routeEvent
  const navItem = (target: View, text: string, count?: ReactNode) => <button onClick={() => nav(target)} className={`nav-item ${view === target ? 'active' : ''}`} aria-current={view === target ? 'page' : undefined}>{text}{count}</button>
  return <div className="app-shell">
    <aside className={menu ? 'sidebar open' : 'sidebar'}>
      <div className="brand"><BrandMark /><span><strong>ASGP</strong><small>Agent security governance</small></span><button className="close-menu" onClick={() => setMenu(false)} aria-label="Close menu"><X size={19} /></button></div>
      <nav aria-label="Main navigation">
        {navItem('overview', 'Command center')}
        {navItem('approvals', 'Approvals', pending > 0 && <span className="nav-count waiting" aria-label={`${pending} waiting`}>{pending}</span>)}
        {navItem('sessions', 'Sessions', <span className="nav-count">{data.sessions.length}</span>)}
        {navItem('drafts', 'Intent drafts')}
        {navItem('policies', 'Policies')}
        {navItem('research', 'Research')}
      </nav>
      <div className="sidebar-foot">
        <div className="system-state" role="status"><span className={`status-dot ${error ? 'offline' : ''}`} />{error ? 'API unreachable' : updated ? 'API reachable' : 'Connecting…'}{updated && <small>{error ? 'Last data' : 'Updated'} {updated.toLocaleTimeString()}</small>}</div>
        <div className="account"><small>Signed in as</small><strong>{account.name}</strong><button onClick={() => void account.signOut()}>Sign out</button></div>
      </div>
    </aside>
    <main>
      <header className="topbar">
        <button className="menu-button" onClick={() => setMenu(true)} aria-label="Open menu"><Menu /></button>
        <div className="title"><h1>{titles[view]}</h1>{ledes[view] && <p className="lede">{ledes[view]}</p>}</div>
        <div className="topbar-actions">
          <label className="theme-control">Theme<select aria-label="Theme" value={theme} onChange={event => setTheme(event.target.value as Theme)}><option value="system">System</option><option value="light">Light</option><option value="dark">Dark</option></select></label>
          <button className="live-pill" onClick={() => void load()} disabled={loading}><RefreshCw size={14} aria-hidden="true" />{loading ? 'Refreshing…' : 'Refresh'}</button>
        </div>
      </header>
      {error && <div className="error-banner" role="alert"><TriangleAlert size={18} aria-hidden="true" /><div><strong>The dashboard can't reach the ASGP API.</strong><span>{error}. {updated ? `Showing data from ${updated.toLocaleTimeString()}.` : 'No data has loaded yet.'} Protected agents fail closed if the API is unavailable.</span></div><button onClick={() => void load()}>Try again</button></div>}
      {loading && !updated && <p role="status" className="loading">Loading dashboard data…</p>}
      {view === 'overview' && <Overview data={data} pending={pending} loading={loading && !updated} offline={Boolean(error)} onEvent={chooseEvent} onNavigate={nav} />}
      {view === 'sessions' && <Sessions data={data} selected={selectedSession} onSelect={chooseSession} onEvent={chooseEvent} />}
      {view === 'approvals' && <ApprovalPage approvals={data.approvals} events={data.events} sessions={data.sessions} details={details} busy={busy} onResolve={resolve} />}
      {view === 'drafts' && <IntentDraftsPage key={0} onConfirmed={() => void load(true)} />}
      {view === 'policies' && <PoliciesPage key={0} />}
      {view === 'research' && <ResearchPage report={evaluation} />}
    </main>
    {shownEvent && <EventDrawer event={shownEvent} findings={data.findings[shownEvent.session_id] || []} onClose={closeEvent} />}
  </div>
}

function Overview({ data, pending, loading, offline, onEvent, onNavigate }: { data: Snapshot; pending: number; loading: boolean; offline: boolean; onEvent: (x: AuditEvent) => void; onNavigate: (x: View) => void }) {
  const hasSessions = data.sessions.length > 0, unknown = loading || offline || !hasSessions
  const verified = Object.values(data.verification), broken = verified.filter(x => !x.valid).length
  const auditValid = verified.length > 0 && broken === 0
  const active = data.sessions.filter(x => x.status === 'active').length
  const counts = { ALLOW: 0, BLOCK: 0, ESCALATE: 0 }
  data.events.forEach(event => { counts[event.outcome] += 1 })
  const summary = loading ? 'Loading…' : offline ? 'Live status is unavailable until the API answers again.'
    : !hasSessions ? 'No agent sessions yet. Confirm an intent draft to start one.'
      : auditValid ? `${data.events.length} ${data.events.length === 1 ? 'decision' : 'decisions'} across ${data.sessions.length} ${data.sessions.length === 1 ? 'session' : 'sessions'}. Every audit chain verifies.`
        : `The audit chain of ${broken} ${broken === 1 ? 'session' : 'sessions'} failed verification. Open Sessions to see which.`
  const withheld = Object.values(data.findings).reduce((total, list) => total + quarantines(list).length, 0)
  const auditLabel = offline ? 'Unavailable' : !hasSessions ? 'No sessions' : auditValid ? 'Valid' : 'Broken'
  return <>
    <p className={`summary ${!unknown && !auditValid ? 'alarm' : ''}`}>{summary}{!unknown && withheld > 0 && ` ${withheld} tool ${withheld === 1 ? 'output was' : 'outputs were'} quarantined before the agent could read ${withheld === 1 ? 'it' : 'them'}.`}</p>
    {pending > 0 && <section className="waiting-strip" aria-label="Waiting for you">
      <p><strong>{pending} {pending === 1 ? 'call is' : 'calls are'} waiting for your decision.</strong> The agent is paused until you approve or reject.</p>
      <button className="primary" onClick={() => onNavigate('approvals')}>Review approvals</button>
    </section>}
    <section className="stats-grid" aria-label="Figures">
      <Figure label="Active sessions" value={unknown ? '–' : String(active)} note={unknown ? '' : `${data.sessions.filter(s => s.risk_score < 40).length} at low risk`} />
      <Figure label="Waiting for you" value={unknown ? '–' : String(pending)} note="Approvals pending" tone={pending > 0 ? 'escalate' : undefined} />
      <Figure label="Blocked actions" value={unknown ? '–' : String(counts.BLOCK)} note={unknown ? '' : `of ${data.events.length} decisions`} tone={counts.BLOCK > 0 ? 'block' : undefined} />
      <Figure label="Audit integrity" value={auditLabel} note={unknown ? '' : `${data.events.length} entries verified`} tone={!unknown && !auditValid ? 'block' : undefined} />
    </section>
    <section className="overview-grid">
      <section className="ledger" aria-labelledby="recent-heading">
        <div className="section-heading"><h2 id="recent-heading">Recent decisions</h2><button className="text-button" onClick={() => onNavigate('sessions')}>All sessions <ChevronRight size={14} aria-hidden="true" /></button></div>
        {data.events.length ? <div className="event-list">{data.events.slice(0, 8).map(event => <EventRow event={event} key={event.event_id} onClick={() => onEvent(event)} showSession />)}</div> : <Empty title="No decisions yet" text="Tool calls checked by ASGP appear here as they happen." />}
      </section>
      <RiskPanel sessions={data.sessions} />
    </section>
  </>
}

function Sessions({ data, selected, onSelect, onEvent }: { data: Snapshot; selected: string; onSelect: (id: string) => void; onEvent: (x: AuditEvent) => void }) {
  const session = data.sessions.find(x => x.session_id === selected) || data.sessions[0]
  if (!session) return <Empty title="No sessions found" text="Confirm an intent draft to create a session, then point an agent at it." />
  const events = data.events.filter(x => x.session_id === session.session_id), risk = data.risk[session.session_id] || [], verify = data.verification[session.session_id]
  const withheld = quarantines(data.findings[session.session_id] || [])
  const ledger = [...events.map(event => ({ at: event.created_at, event })), ...withheld.map(quarantine => ({ at: quarantine.created_at, quarantine }))].sort((a, b) => +new Date(b.at) - +new Date(a.at))
  return <div className="sessions-layout">
    <section className="session-list" aria-label="Sessions">
      {data.sessions.map(item => <button key={item.session_id} onClick={() => onSelect(item.session_id)} className={item.session_id === session.session_id ? 'session-option selected' : 'session-option'} aria-current={item.session_id === session.session_id ? 'true' : undefined}>
        <span className="session-name"><strong>{item.intent}</strong><small className="mono">{short(item.session_id)}</small></span>
        <span className={`risk-score risk-${riskLevel(item.risk_score)}`} title="Session risk">{item.risk_score}</span>
      </button>)}
    </section>
    <div className="session-detail">
      <section className="detail-head">
        <div><div className="title-line"><h2>{session.intent}</h2><span className={`state ${session.status}`}>{session.status === 'active' ? 'Active' : 'Revoked'}</span></div><p className="mono">{session.session_id}</p></div>
        <div className={`audit-seal ${verify?.valid ? 'valid' : 'invalid'}`}><small>Audit chain</small><strong>{verify?.valid ? `Verified, ${verify.event_count} entries` : 'Not verified'}</strong></div>
      </section>
      <section className="policy-grid" aria-label="Confirmed scope">
        <Info label="Allowed tools" value={session.allowed_tools.join(', ') || 'None'} />
        <Info label="Forbidden tools" value={session.forbidden_tools.join(', ') || 'None'} />
        <Info label="Allowed folders" value={session.allowed_paths.join(', ') || 'None'} />
        <Info label="Allowed destinations" value={session.allowed_destinations.join(', ') || 'None'} />
        <Info label="Intent version" value={`v${session.anchor_version}`} />
        <Info label="Intent hash" value={`${short(session.intent_anchor_hash, 16)}…`} mono />
      </section>
      <section className="risk-history">
        <div className="section-heading"><h2>Risk over time</h2><span className={`risk-score risk-${riskLevel(session.risk_score)}`}>{session.risk_score} now</span></div>
        {risk.length ? <div className="risk-bars" role="img" aria-label={`Risk after each change: ${risk.map(p => p.new_score).join(', ')}`}>{risk.map((point, i) => <div className="risk-column" key={`${point.action_id}-${i}`} title={`${label(point.reason)}: ${point.new_score}`}><span className={`risk-${riskLevel(point.new_score)}`} style={{ height: `${Math.max(3, point.new_score)}%` }} /><small>{point.new_score}</small></div>)}</div> : <Empty title="No risk changes" text="The session has not made a checked tool call yet." />}
      </section>
      <section className="ledger">
        <div className="section-heading"><h2>Decisions</h2><span className="muted">{ledger.length}</span></div>
        {ledger.length ? ledger.map(item => 'event' in item && item.event ? <EventRow event={item.event} key={item.event.event_id} onClick={() => onEvent(item.event)} /> : <QuarantineRow quarantine={(item as { quarantine: Quarantine }).quarantine} key={(item as { quarantine: Quarantine }).quarantine.key} />) : <Empty title="No decisions yet" text="Decisions appear once the agent asks to use a tool." />}
      </section>
    </div>
  </div>
}

function EventDrawer({ event, findings, onClose }: { event: AuditEvent; findings: Finding[]; onClose: () => void }) {
  const contributing = findings.filter(f => event.finding_codes.includes(f.code))
  useEffect(() => { const handle = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }; window.addEventListener('keydown', handle); return () => window.removeEventListener('keydown', handle) }, [onClose])
  return <div className="drawer-backdrop" onMouseDown={onClose}>
    <aside className="drawer" onMouseDown={e => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Event details" tabIndex={-1}>
      <div className={`drawer-head outcome-${event.outcome.toLowerCase()}`}>
        <div><span className={`decision ${event.outcome.toLowerCase()}`}>{outcomeWord[event.outcome]}</span><h2>{event.tool_name}</h2><p>Entry {event.sequence}, {new Date(event.created_at).toLocaleString()}</p></div>
        <button onClick={onClose} aria-label="Close details"><X /></button>
      </div>
      <section><h3>{event.outcome === 'BLOCK' ? 'ASGP stopped this call before it ran.' : event.outcome === 'ESCALATE' ? 'ASGP paused this call for a person to decide.' : 'ASGP let this call run: every check passed.'}</h3>
        {event.reason_codes.map(code => <p className="reason" key={code}><span>{reasonText(code)}</span><code>{code}</code></p>)}
      </section>
      {contributing.length > 0 && <section><h3>Findings</h3>{contributing.map(f => <article className={`finding severity-${f.severity}`} key={f.finding_id}><div><span className={`severity ${f.severity}`}>{label(f.severity)}</span><strong>{reasonText(f.code)}</strong></div><p>{f.evidence}</p><small>{Math.round(f.confidence * 100)}% confidence, +{f.risk_delta} risk</small></article>)}</section>}
      <section><h3>Arguments</h3><pre>{JSON.stringify(event.safe_parameters, null, 2)}</pre><small className="muted">Known secret fields are redacted before storage.</small></section>
      <section><h3>Trace</h3>
        <div className="trace"><Info label="Call risk" value={event.action_risk != null ? String(event.action_risk) : 'Not recorded'} /><Info label="Session risk" value={`${event.risk_before} → ${event.risk_after}`} /><Info label="Entry hash" value={`${short(event.entry_hash, 16)}…`} mono /><Info label="Previous hash" value={`${short(event.previous_hash, 16)}…`} mono /></div>
        <div className="timings">{Object.entries(event.stage_timings_ms).map(([name, value]) => <span key={name}>{label(name)} <strong>{value.toFixed(1)} ms</strong></span>)}</div>
      </section>
    </aside>
  </div>
}

function Figure({ label: name, value, note, tone }: { label: string; value: string; note: string; tone?: string }) { return <article className={tone ? `tone-${tone}` : undefined}><p>{name}</p><strong>{value}</strong><small>{note}</small></article> }
function EventRow({ event, onClick, showSession = false }: { event: AuditEvent; onClick: () => void; showSession?: boolean }) {
  const outcome = event.outcome.toLowerCase()
  return <button className={`event outcome-${outcome}`} onClick={onClick}>
    <span className={`decision ${outcome}`}>{outcomeWord[event.outcome]}</span>
    <span className="event-main"><strong>{event.tool_name}</strong><span>{event.reason_codes[0] ? reasonText(event.reason_codes[0]) : 'Every check passed.'}</span></span>
    <span className="event-meta">{showSession && <small className="mono">{short(event.session_id)}</small>}{event.action_risk != null && <span className="risk-move" title="The call's own risk score: review from 40, block from 70">Call {event.action_risk}</span>}<span className="risk-move" title="Session risk before and after this call">{event.risk_before === event.risk_after ? `Session ${event.risk_after}` : `Session ${event.risk_before}→${event.risk_after}`}</span><small>{timeAgo(event.created_at)}</small></span>
  </button>
}
function QuarantineRow({ quarantine }: { quarantine: Quarantine }) {
  return <div className="event outcome-quarantine">
    <span className="decision quarantine">Quarantined</span>
    <span className="event-main"><strong>{sourceName(quarantine.source)}</strong><span>ASGP withheld this tool's output from the agent. {reasonText(quarantine.codes[0])}</span></span>
    <span className="event-meta"><small className="mono">{quarantine.codes.join(', ')}</small><small>{timeAgo(quarantine.created_at)}</small></span>
  </div>
}
function RiskPanel({ sessions }: { sessions: Session[] }) {
  const sorted = useMemo(() => [...sessions].sort((a, b) => b.risk_score - a.risk_score).slice(0, 6), [sessions])
  return <section className="risk-panel" aria-labelledby="risk-heading">
    <div className="section-heading"><h2 id="risk-heading">Sessions by risk</h2></div>
    {sorted.length ? sorted.map(s => <div className="risk-row" key={s.session_id}><div><strong>{s.intent}</strong><small className="mono">{short(s.session_id)}</small></div><div className="risk-track" aria-hidden="true"><span className={`risk-${riskLevel(s.risk_score)}`} style={{ width: `${s.risk_score}%` }} /></div><b className={`risk-${riskLevel(s.risk_score)}`}>{s.risk_score}</b></div>) : <Empty title="No sessions" text="Session risk shows here once a session exists." />}
    {sorted.length > 0 && <p className="footnote">Each call gets its own score from the tool's sensitivity and any signals: 40 or more needs review, 70 or more is blocked. The session score adds up the signals; once it reaches 70, even allowed calls go to review.</p>}
  </section>
}
function Info({ label: name, value, mono = false }: { label: string; value: string; mono?: boolean }) { return <div className="info"><small>{name}</small><strong className={mono ? 'mono' : ''}>{value}</strong></div> }
function Empty({ title, text }: { title: string; text: string }) { return <div className="empty-state"><strong>{title}</strong><p>{text}</p></div> }

type SessionBanner = { kind: 'unreachable' | 'error'; message: string }
const isUnreachable = (err: unknown): boolean =>
  !(err instanceof ApiError) || err.status === undefined || err.status >= 500

function SignInGate() {
  const [account, setAccount] = useState<string | null>(null)
  const [checking, setChecking] = useState(true)
  const [retrying, setRetrying] = useState(false)
  const [error, setError] = useState('')
  const [banner, setBanner] = useState<SessionBanner | null>(null)
  const [busy, setBusy] = useState(false)
  const mountedRef = useRef(true)
  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false }
  }, [])
  const checkSession = useCallback(async (initial = false) => {
    if (!initial) setRetrying(true)
    try {
      const a = await api.account()
      if (mountedRef.current) { setAccount(a.name); setBanner(null) }
    } catch (err) {
      if (!mountedRef.current) return
      if (err instanceof ApiError && err.status === 401) setBanner(null)
      else if (isUnreachable(err)) setBanner({ kind: 'unreachable', message: err instanceof Error ? err.message : 'The dashboard could not reach the ASGP API' })
      else setBanner({ kind: 'error', message: err instanceof Error ? err.message : 'Could not verify sign-in' })
    } finally {
      if (mountedRef.current) {
        if (initial) setChecking(false)
        else setRetrying(false)
      }
    }
  }, [])
  useEffect(() => {
    clearLegacyKeys()
    const expired = () => setAccount(null)
    window.addEventListener('asgp-signed-out', expired)
    // oxlint-disable-next-line react/set-state-in-effect -- initial session check synchronizes external API state
    void checkSession(true)
    return () => { window.removeEventListener('asgp-signed-out', expired) }
  }, [checkSession])
  const signOut = async () => { try { await api.signOut(); setAccount(null); setError(''); setBanner(null) } catch { setError('Sign out failed. Try again to end the server session.') } }
  if (checking) return <main className="signin-page"><p role="status">Checking sign-in…</p></main>
  if (account) return <>{error && <p role="alert" className="error-banner">{error}</p>}<AccountContext.Provider value={{ name: account, signOut }}><App key={account} /></AccountContext.Provider></>
  return <main className="signin-page"><div className="signin-card">
    <div className="brand"><BrandMark /><span><strong>ASGP</strong><small>Agent security governance</small></span></div>
    <h1>Sign in to ASGP</h1><p>Use your own user or administrator key. You will see only your own sessions and approvals.</p>
    {banner && <div className="error-banner" role="alert"><TriangleAlert size={18} aria-hidden="true" /><div>{banner.kind === 'unreachable' ? <><strong>The dashboard can't reach the ASGP API.</strong><span>{banner.message}. Check that the API is running and try again.</span></> : <strong>{banner.message}</strong>}</div><button type="button" disabled={retrying} onClick={() => void checkSession()}>{retrying ? 'Checking…' : 'Try again'}</button></div>}
    <form className="signin-form" onSubmit={async e => {
      e.preventDefault(); if (busy || retrying) return; const input = e.currentTarget.elements.namedItem('apiKey') as HTMLInputElement
      const key = input.value; input.value = ''; setBusy(true); setError(''); setBanner(null)
      try { const result = await api.signIn(key); setBanner(null); setError(''); setAccount(result.name) } catch (err) {
        if (isUnreachable(err)) setBanner({ kind: 'unreachable', message: err instanceof Error ? err.message : 'The dashboard could not reach the ASGP API' })
        else setError(err instanceof Error ? err.message : 'Sign in failed')
      } finally { setBusy(false) }
    }}><label htmlFor="apiKey">API key</label><input id="apiKey" name="apiKey" type="password" autoComplete="off" required disabled={busy} /><button className="primary" disabled={busy || retrying}>Sign in</button></form>
    {error && <p role="alert">{error}</p>}
  </div></main>
}
export default SignInGate
