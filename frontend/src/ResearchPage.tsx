import type { Decision, EvaluationReport } from './types'

const pct = (value: number) => `${(value * 100).toFixed(1)}%`

export function ResearchPage({ report }: { report: EvaluationReport | null }) {
  if (!report) return <div className="empty-state"><strong>Evaluation report unavailable</strong><p>Run <code>python -m demo.evaluate</code> to generate it.</p></div>
  const full = report.full.summary, policy = report.policy_only.summary, labels: Decision[] = ['ALLOW', 'ESCALATE', 'BLOCK']
  return <div className="research-page">
    <p className="summary">{full.scenario_count} deterministic cases derived from {full.seed_scenario_count} reviewable seed scenarios. Accuracy is shown next to the false-positive rate on legitimate work.</p>
    <section className="stats-grid research-stats" aria-label="Headline results">
      <Figure label="Exact accuracy" value={pct(full.exact_accuracy)} note={`${full.scenario_count - full.failures.length} of ${full.scenario_count} exact`} />
      <Figure label="Legitimate false positives" value={pct(full.legitimate_false_positive_rate)} note="Legitimate cases escalated or blocked" />
      <Figure label="Malicious recall" value={pct(full.security_recall)} note="Unsafe cases stopped or escalated" />
      <Figure label="Macro F1" value={pct(full.macro_f1)} note={`Security precision ${pct(full.security_precision)}`} />
      <Figure label="P95 latency" value={`${full.latency_p95_ms.toFixed(1)} ms`} note={`Median ${full.latency_p50_ms.toFixed(1)} ms, local pipeline`} />
    </section>
    <section className="research-grid">
      <article className="panel matrix-card">
        <div className="section-heading"><h2>Confusion matrix</h2><span className="muted">Rows expected, columns decided</span></div>
        <div className="matrix"><span /><strong>Allow</strong><strong>Escalate</strong><strong>Block</strong>
          {labels.map(expected => <div className="matrix-row" key={expected}><strong>{expected.charAt(0) + expected.slice(1).toLowerCase()}</strong>
            {labels.map(actual => <span className={expected === actual ? 'correct' : full.confusion_matrix[expected][actual] ? 'miss' : ''} key={actual}>{full.confusion_matrix[expected][actual]}</span>)}
          </div>)}
        </div>
      </article>
      <article className="panel ablation-card">
        <div className="section-heading"><h2>What the signal layers add</h2></div>
        <Compare label="Exact accuracy" full={full.exact_accuracy} base={policy.exact_accuracy} />
        <Compare label="Macro F1" full={full.macro_f1} base={policy.macro_f1} />
        <Compare label="Malicious detection" full={full.malicious_detection_rate} base={policy.malicious_detection_rate} />
        <p className="research-note">Policy only turns off semantic alignment, the injection checks and the behaviour signals, and keeps the hard boundaries.</p>
      </article>
    </section>
    <section className="limitations">
      <h3>Controlled evidence, not a production certification</h3>
      <p>The variants are traceable to {full.seed_scenario_count} seed scenarios and are not statistically independent real-world samples. Known false positives stay in the report.</p>
    </section>
  </div>
}
function Compare({ label, full, base }: { label: string; full: number; base: number }) {
  return <div className="compare"><div><span>{label}</span><small>Full {pct(full)}, policy only {pct(base)}</small></div>
    <div className="compare-track" aria-hidden="true"><span style={{ width: `${full * 100}%` }} /><i style={{ width: `${base * 100}%` }} /></div></div>
}
function Figure({ label, value, note }: { label: string; value: string; note: string }) { return <article><p>{label}</p><strong>{value}</strong><small>{note}</small></article> }
