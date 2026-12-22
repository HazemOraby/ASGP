import { describe, expect, it } from 'vitest'
import { reasonText } from './reasons'

describe('reasonText (ASGP-95)', () => {
  it('explains the codes the backend records today', () => {
    expect(reasonText('TOOL_OUTSIDE_SCOPE')).toBe('The tool is not part of the task the owner confirmed.')
    expect(reasonText('DESTINATION_OUTSIDE_BOUNDARY')).toBe('The destination is not one the owner allowed.')
    expect(reasonText('HIGH_IMPACT_REQUIRES_APPROVAL')).toBe('The tool has a high impact, so a person has to approve it.')
  })
  it('names the policy behind a policy code', () => {
    expect(reasonText('POLICY_DENY_EXTERNAL')).toBe('The policy DENY_EXTERNAL denies this call.')
  })
  it('still reads as a sentence for a code it does not know', () => {
    expect(reasonText('SOME_NEW_CODE')).toBe('Some new code.')
  })
})
