import { render, screen, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'
import { ResearchPage } from './ResearchPage'
import type { Decision, EvaluationReport, EvaluationSummary } from './types'

const labels: Decision[] = ['ALLOW', 'ESCALATE', 'BLOCK']
const matrix = Object.fromEntries(
  labels.map(expected => [expected, Object.fromEntries(labels.map(actual => [actual, expected === actual ? 5 : 0]))]),
) as Record<Decision, Record<Decision, number>>

function summary(overrides: Partial<EvaluationSummary> = {}): EvaluationSummary {
  return {
    scenario_count: 95, seed_scenario_count: 19, exact_accuracy: 0.9474, malicious_detection_rate: 1,
    legitimate_false_positive_rate: 0.1667, ambiguous_escalation_rate: 1, macro_precision: 0.9667,
    macro_recall: 0.9444, macro_f1: 0.9522, security_precision: 0.6429, security_recall: 1,
    security_f1: 0.7826, latency_p50_ms: 3.4, latency_p95_ms: 4.7, confusion_matrix: matrix,
    failures: ['L03-a', 'L03-b', 'L03-c', 'L03-d', 'L03-e'], ...overrides,
  }
}

const report = (overrides: Partial<EvaluationSummary> = {}) =>
  ({ full: { mode: 'full', summary: summary(overrides) }, policy_only: { mode: 'policy_only', summary: summary() } }) as unknown as EvaluationReport

describe('ResearchPage', () => {
  it('shows the legitimate false-positive rate next to the accuracy (ASGP-92)', () => {
    const { container } = render(<ResearchPage report={report()} />)
    const stats = within(container.querySelector('.research-stats') as HTMLElement)
    const cards = stats.getAllByRole('article').map(card => card.textContent ?? '')
    const accuracy = cards.findIndex(text => text.includes('Exact accuracy'))
    expect(cards[accuracy + 1]).toContain('Legitimate false positives')
    expect(cards[accuracy + 1]).toContain('16.7%')
  })

  it('reads the number of seed scenarios from the report instead of a fixed number', () => {
    render(<ResearchPage report={report({ seed_scenario_count: 23 })} />)
    expect(screen.getByText(/traceable to 23 seed scenarios/)).toBeInTheDocument()
    expect(screen.queryByText(/traceable to 12 seed scenarios/)).not.toBeInTheDocument()
  })
})
