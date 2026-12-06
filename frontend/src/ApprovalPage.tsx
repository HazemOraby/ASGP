import { Check, CheckCircle2, Clock3, Siren, X } from 'lucide-react'
import { useEffect } from 'react'
import type { Approval, ApprovalAction, AuditEvent } from './types'

type Props = {
  approvals: Approval[]
  events: AuditEvent[]
  // Calls of sessions the viewer does not own: they approve as the owner's backup (ASGP-85).
  details?: Record<string, ApprovalAction>
  busy: string
  onResolve: (approval: Approval, resolution: 'approved' | 'rejected') => void
}

export function ApprovalPage({ approvals, events, details = {}, busy, onResolve }: Props) {
  useEffect(() => {
    const id = window.location.pathname.match(/^\/approvals\/([^/]+)$/)?.[1]
    if (id) document.getElementById(`approval-${id}`)?.scrollIntoView()
  }, [approvals])
  return <section className="approvals-page">
    <div className="approval-intro"><div className="intro-icon"><Siren /></div><div>
      <p className="eyebrow">HUMAN IN THE LOOP</p>
      <h2>Review uncertain actions before they run</h2>
      <p>Approval is bound to the exact action digest. Changed parameters require a new decision.</p>
    </div></div>
    {approvals.length ? <div className="approval-grid">{approvals.map(approval => {
      const detail = details[approval.approval_id]
      const event = events.find(item => item.action_id === approval.action_id &&
        item.session_id === approval.session_id && item.outcome === 'ESCALATE') ??
        (detail && detail.action_id === approval.action_id && detail.session_id === approval.session_id
          ? detail : undefined)
      return <article className="approval-card" id={`approval-${approval.approval_id}`} key={approval.approval_id}>
        <div className="approval-top"><span className="decision escalate">ESCALATED</span>
          <span><Clock3 size={13} /> {new Date(approval.expires_at).toLocaleString()}</span></div>
        <h3>{approval.tool_name}</h3><p>Session <code>{approval.session_id.slice(0, 8)}</code> requested a sensitive action.</p>
        {detail?.owner && !events.some(item => item.session_id === approval.session_id) &&
          <p>You are the backup approver for <strong>{detail.owner}</strong>.</p>}
        <a href={`/approvals/${encodeURIComponent(approval.approval_id)}#approval-${encodeURIComponent(approval.approval_id)}`}>Link to this approval</a>
        {event ? <><h4>Reasons for escalation</h4>
          <ul>{event.reason_codes.map(code => <li key={code}>{code.replaceAll('_', ' ')}</li>)}</ul>
          <h4>Tool arguments (sensitive values redacted)</h4>
          <pre>{JSON.stringify(event.safe_parameters, null, 2)}</pre>
        </> : <p role="alert">Action details are unavailable. Approval is disabled until they can be reviewed.</p>}
        <div className="approval-actions">
          <button disabled={busy === approval.approval_id} onClick={() => onResolve(approval, 'rejected')} className="reject"><X size={16} /> Reject</button>
          <button disabled={busy === approval.approval_id || !event} onClick={() => onResolve(approval, 'approved')} className="approve"><Check size={16} /> Approve once</button>
        </div>
      </article>
    })}</div> : <div className="empty-state"><CheckCircle2 /><strong>Approval queue is clear</strong><p>No agent action is waiting for a human decision.</p></div>}
  </section>
}
