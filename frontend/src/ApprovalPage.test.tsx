import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { ApprovalPage } from './ApprovalPage'
import { approval, escalation, session } from './test/fixtures'

describe('ApprovalPage', () => {
  it('keeps Approve disabled when the action details cannot be loaded', async () => {
    const onResolve = vi.fn()
    render(<ApprovalPage approvals={[approval]} events={[]} busy="" onResolve={onResolve} />)

    expect(screen.getByRole('alert')).toHaveTextContent('Approval is disabled until they can be reviewed')
    const approve = screen.getByRole('button', { name: /approve once/i })
    expect(approve).toBeDisabled()
    await userEvent.click(approve)
    expect(onResolve).not.toHaveBeenCalled()
    // Rejecting is always possible: refusing an action never needs the details.
    expect(screen.getByRole('button', { name: /reject/i })).toBeEnabled()
  })

  it('shows the reasons and only the redacted arguments before a decision', () => {
    render(<ApprovalPage approvals={[approval]} events={[escalation]} busy="" onResolve={vi.fn()} />)

    // Plain language first, with the exact code beside it for the audit trail.
    expect(screen.getByText("The call's own risk score, from the tool's sensitivity and any signals, reached the level that needs a person.")).toBeInTheDocument()
    expect(screen.getByText('RISK_THRESHOLD_ESCALATE')).toBeInTheDocument()
    expect(screen.getByText(/Tool arguments \(sensitive values redacted\)/)).toBeInTheDocument()
    expect(screen.getByText(/"api_key": "\[REDACTED\]"/)).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /approve once/i })).toBeEnabled()
  })

  it('ignores an escalation event from another session or action', () => {
    const other = { ...escalation, session_id: 'another-session' }
    render(<ApprovalPage approvals={[approval]} events={[other]} busy="" onResolve={vi.fn()} />)

    expect(screen.getByRole('alert')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /approve once/i })).toBeDisabled()
  })

  it('sends approve and reject for the exact approval', async () => {
    const onResolve = vi.fn()
    render(<ApprovalPage approvals={[approval]} events={[escalation]} busy="" onResolve={onResolve} />)

    await userEvent.click(screen.getByRole('button', { name: /approve once/i }))
    await userEvent.click(screen.getByRole('button', { name: /reject/i }))
    expect(onResolve.mock.calls).toEqual([
      [approval, 'approved'],
      [approval, 'rejected'],
    ])
  })

  it('disables both buttons while a decision is being sent', () => {
    render(
      <ApprovalPage approvals={[approval]} events={[escalation]} busy={approval.approval_id} onResolve={vi.fn()} />,
    )
    expect(screen.getByRole('button', { name: /approve once/i })).toBeDisabled()
    expect(screen.getByRole('button', { name: /reject/i })).toBeDisabled()
  })

  it('lets a backup approver review the escalated call of another user', () => {
    const detail = {
      approval_id: approval.approval_id,
      action_id: approval.action_id,
      session_id: approval.session_id,
      owner: 'alice',
      tool_name: 'send_email',
      reason_codes: ['RISK_THRESHOLD_ESCALATE'],
      safe_parameters: { to: 'reviewer@example.test', api_key: '[REDACTED]' },
    }
    render(
      <ApprovalPage approvals={[approval]} events={[]} details={{ [approval.approval_id]: detail }}
        busy="" onResolve={vi.fn()} />,
    )
    expect(screen.getByText(/backup approver for/)).toHaveTextContent('alice')
    expect(screen.getByText(/"api_key": "\[REDACTED\]"/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /approve once/i })).toBeEnabled()
  })

  it('ignores details that belong to another action', () => {
    const detail = {
      approval_id: approval.approval_id, action_id: 'other-action', session_id: approval.session_id,
      owner: 'alice', tool_name: 'send_email', reason_codes: [], safe_parameters: {},
    }
    render(
      <ApprovalPage approvals={[approval]} events={[]} details={{ [approval.approval_id]: detail }}
        busy="" onResolve={vi.fn()} />,
    )
    expect(screen.getByRole('button', { name: /approve once/i })).toBeDisabled()
  })

  it('shows an empty queue', () => {
    render(<ApprovalPage approvals={[]} events={[]} busy="" onResolve={vi.fn()} />)
    expect(screen.getByText('Approval queue is clear')).toBeInTheDocument()
  })

  it('puts the task the owner confirmed beside the call, with the risk change (ASGP-95)', () => {
    render(<ApprovalPage approvals={[approval]} events={[escalation]} sessions={[session]} busy="" onResolve={vi.fn()} />)
    const confirmed = screen.getByRole('region', { name: 'What the owner confirmed' })
    expect(confirmed).toHaveTextContent('Read my latest email and reply to the reviewer')
    expect(confirmed).toHaveTextContent('read_email, send_email')
    expect(confirmed).toHaveTextContent('reviewer@example.test')
    expect(screen.getByRole('region', { name: 'What the agent asks to do' })).toHaveTextContent('"to": "reviewer@example.test"')
    // ASGP-96: the call's own score explains the threshold; the session risk sits beside it.
    expect(screen.getByText(/before this call/)).toHaveTextContent('This call scores 45 (review from 40, block from 70). Session risk 10 before this call, 35 after it.')
    expect(screen.getByRole('link', { name: 'Link to this approval' })).toHaveClass('permalink')
  })

  it('tells a backup approver that only the owner sees the confirmed task', () => {
    render(<ApprovalPage approvals={[approval]} events={[escalation]} sessions={[]} busy="" onResolve={vi.fn()} />)
    expect(screen.getByText('Only the session owner can see the confirmed task.')).toBeInTheDocument()
  })

  it('leaves the call score out for events recorded before it was stored', () => {
    render(<ApprovalPage approvals={[approval]} events={[{ ...escalation, action_risk: null }]} busy="" onResolve={vi.fn()} />)
    expect(screen.getByText(/before this call/)).toHaveTextContent('Session risk 10 before this call, 35 after it.')
    expect(screen.queryByText(/This call scores/)).not.toBeInTheDocument()
  })
})
