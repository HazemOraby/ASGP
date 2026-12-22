import { Check, X } from 'lucide-react'
import { useEffect, useState } from 'react'
import type { Approval, ApprovalAction, AuditEvent, Session } from './types'
import { reasonText } from './reasons'

type Props = {
  approvals: Approval[]
  events: AuditEvent[]
  // The owner's confirmed task for each session they own; a backup approver has none.
  sessions?: Session[]
  // Calls of sessions the viewer does not own: they approve as the owner's backup (ASGP-85).
  details?: Record<string, ApprovalAction>
  busy: string
  onResolve: (approval: Approval, resolution: 'approved' | 'rejected') => void
}

function timeLeft(expires: string, now: number): string {
  const seconds = Math.floor((new Date(expires).getTime() - now) / 1000)
  if (seconds <= 0) return 'Expired'
  if (seconds < 60) return `Expires in ${seconds}s`
  if (seconds < 3600) return `Expires in ${Math.floor(seconds / 60)} min`
  return `Expires in ${Math.floor(seconds / 3600)} h ${Math.floor((seconds % 3600) / 60)} min`
}

const list = (items: string[]) => items.length ? items.join(', ') : 'None'

export function ApprovalPage({ approvals, events, sessions = [], details = {}, busy, onResolve }: Props) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => { const timer = window.setInterval(() => setNow(Date.now()), 15000); return () => window.clearInterval(timer) }, [])
  useEffect(() => {
    const id = window.location.pathname.match(/^\/approvals\/([^/]+)$/)?.[1]
    if (id) document.getElementById(`approval-${id}`)?.scrollIntoView()
  }, [approvals])
  if (!approvals.length) return <div className="empty-state"><strong>Approval queue is clear</strong><p>No agent call is waiting for a decision.</p></div>
  return <section className="approvals-page">{approvals.map(approval => {
    const detail = details[approval.approval_id]
    const event = events.find(item => item.action_id === approval.action_id &&
      item.session_id === approval.session_id && item.outcome === 'ESCALATE')
    const call = event ?? (detail && detail.action_id === approval.action_id && detail.session_id === approval.session_id
      ? detail : undefined)
    const session = sessions.find(item => item.session_id === approval.session_id)
    const link = `/approvals/${encodeURIComponent(approval.approval_id)}#approval-${encodeURIComponent(approval.approval_id)}`
    return <article className="approval-card" id={`approval-${approval.approval_id}`} key={approval.approval_id} aria-labelledby={`approval-title-${approval.approval_id}`}>
      <header className="approval-top">
        <div><span className="decision escalate">Waiting for you</span>
          <h3 id={`approval-title-${approval.approval_id}`}>{approval.tool_name}</h3>
          <p>Session <code>{approval.session_id.slice(0, 8)}</code> asks to run this tool.</p>
          {detail?.owner && !session && <p>You are the backup approver for <strong>{detail.owner}</strong>.</p>}
        </div>
        <div className="approval-meta"><span className="expiry">{timeLeft(approval.expires_at, now)}</span><a className="permalink" href={link}>Link to this approval</a></div>
      </header>
      {call ? <>
        <div className="approval-compare">
          <section aria-label="What the owner confirmed">
            <h4>What the owner confirmed</h4>
            {session ? <dl>
              <div><dt>Task</dt><dd>{session.intent}</dd></div>
              <div><dt>Allowed tools</dt><dd>{list(session.allowed_tools)}</dd></div>
              <div><dt>Allowed folders</dt><dd>{list(session.allowed_paths)}</dd></div>
              <div><dt>Allowed destinations</dt><dd>{list(session.allowed_destinations)}</dd></div>
            </dl> : <p className="muted">Only the session owner can see the confirmed task.</p>}
          </section>
          <section aria-label="What the agent asks to do">
            <h4>Tool arguments (sensitive values redacted)</h4>
            <pre>{JSON.stringify(call.safe_parameters, null, 2)}</pre>
          </section>
        </div>
        <h4>Why ASGP paused it</h4>
        <ul className="reasons">{call.reason_codes.map(code => <li key={code}><span>{reasonText(code)}</span><code>{code}</code></li>)}</ul>
        {event && <p className="risk-line">{event.action_risk != null && <>This call scores <strong>{event.action_risk}</strong> (review from 40, block from 70). </>}Session risk <strong>{event.risk_before}</strong> before this call, <strong>{event.risk_after}</strong> after it.</p>}
      </> : <p role="alert">Action details are unavailable. Approval is disabled until they can be reviewed.</p>}
      <div className="approval-actions">
        <button disabled={busy === approval.approval_id} onClick={() => onResolve(approval, 'rejected')} className="reject"><X size={16} aria-hidden="true" /> Reject</button>
        <button disabled={busy === approval.approval_id || !call} onClick={() => onResolve(approval, 'approved')} className="approve"><Check size={16} aria-hidden="true" /> Approve once</button>
      </div>
    </article>
  })}</section>
}
