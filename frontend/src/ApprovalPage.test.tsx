import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'
import { ApprovalPage } from './ApprovalPage'
import { approval, escalation } from './test/fixtures'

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

    expect(screen.getByText('RISK THRESHOLD ESCALATE')).toBeInTheDocument()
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
})
