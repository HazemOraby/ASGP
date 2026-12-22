import type { Approval, AuditEvent, AuditVerification, Session } from '../types'

export const SESSION_ID = '11111111-2222-4333-8444-555555555555'
export const ACTION_ID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
export const APPROVAL_ID = '99999999-8888-4777-8666-555555555555'

export const session: Session = {
  session_id: SESSION_ID,
  intent: 'Read my latest email and reply to the reviewer',
  allowed_tools: ['read_email', 'send_email'],
  forbidden_tools: [],
  allowed_paths: [],
  allowed_destinations: ['reviewer@example.test'],
  anchor_version: 1,
  risk_score: 35,
  intent_anchor_hash: 'f'.repeat(64),
  status: 'active',
  created_at: '2026-12-03T10:00:00Z',
  owner: 'alice',
}

export const approval: Approval = {
  approval_id: APPROVAL_ID,
  action_id: ACTION_ID,
  session_id: SESSION_ID,
  tool_name: 'send_email',
  status: 'pending',
  expires_at: '2026-12-03T10:05:00Z',
  created_at: '2026-12-03T10:00:00Z',
  resolved_at: null,
}

/** The escalation as the audit log stores it: arguments already redacted by the backend. */
export const escalation: AuditEvent = {
  event_id: 'event-1',
  action_id: ACTION_ID,
  session_id: SESSION_ID,
  tool_name: 'send_email',
  safe_parameters: { to: 'reviewer@example.test', api_key: '[REDACTED]' },
  outcome: 'ESCALATE',
  reason_codes: ['RISK_THRESHOLD_ESCALATE'],
  action_risk: 45,
  sequence: 1,
  previous_hash: '0'.repeat(64),
  entry_hash: '1'.repeat(64),
  risk_before: 10,
  risk_after: 35,
  finding_codes: [],
  stage_timings_ms: {},
  created_at: '2026-12-03T10:00:00Z',
}

export const verification: AuditVerification = {
  session_id: SESSION_ID,
  valid: true,
  event_count: 1,
  verified_hash: '1'.repeat(64),
  errors: [],
}
