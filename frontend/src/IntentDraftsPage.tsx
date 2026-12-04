import { useEffect, useState } from 'react'
import type { FormEvent } from 'react'
import { api } from './api'
import type { ConfirmedIntent, DraftScope, IntentDraft } from './types'

const scopeFields = {
  allowed_tools: 'Allowed tools',
  forbidden_tools: 'Forbidden tools',
  allowed_paths: 'Allowed paths',
  allowed_destinations: 'Allowed destinations',
} as const
const fields = Object.keys(scopeFields) as (keyof DraftScope)[]
const splitLines = (value: string) => [...new Set(value.split('\n').map(line => line.trim()).filter(Boolean))]

export function IntentDraftsPage({ onConfirmed }: { onConfirmed: () => void }) {
  const [drafts, setDrafts] = useState<IntentDraft[]>([])
  const [selected, setSelected] = useState('')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [refresh, setRefresh] = useState(0)

  useEffect(() => {
    let active = true
    api.drafts().then(
      items => { if (active) { setDrafts(items); setLoading(false) } },
      err => { if (active) { setError(err.message); setLoading(false) } },
    )
    return () => { active = false }
  }, [refresh])

  const draft = drafts.find(item => item.draft_id === selected) ?? drafts[0]
  function update(updated: IntentDraft) {
    setDrafts(items => items.map(item => item.draft_id === updated.draft_id ? updated : item))
  }

  return <div className="governance-page">
    <section className="card governance-card" aria-label="Your intent drafts">
      <div className="governance-heading">
        <h2>Your drafts</h2>
        <button type="button" disabled={loading} onClick={() => {
          setError(''); setLoading(true); setRefresh(value => value + 1)
        }}>Refresh drafts</button>
      </div>
      <p>Review the proposed permissions before creating a session.</p>
      {loading && <p role="status">Loading drafts…</p>}
      {error && <p role="alert">{error}</p>}
      {!loading && !error && drafts.length === 0 && <p>No intent drafts have been assigned to you.</p>}
      {draft && <label>Draft to review
        <select value={draft.draft_id} onChange={event => setSelected(event.target.value)}>
          {drafts.map(item => <option key={item.draft_id} value={item.draft_id}>
            {item.intent} · {item.status} · {item.draft_id.slice(0, 8)}
          </option>)}
        </select>
      </label>}
    </section>
    {draft && <DraftDetails key={draft.draft_id} draft={draft} update={update} onConfirmed={onConfirmed} />}
  </div>
}

function DraftDetails({ draft, update, onConfirmed }: {
  draft: IntentDraft
  update: (draft: IntentDraft) => void
  onConfirmed: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [result, setResult] = useState<ConfirmedIntent | null>(null)
  const [status, setStatus] = useState('')
  const pending = draft.status === 'pending'

  async function confirm(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const edits: DraftScope = {
      allowed_tools: splitLines(String(form.get('allowed_tools'))),
      forbidden_tools: splitLines(String(form.get('forbidden_tools'))),
      allowed_paths: splitLines(String(form.get('allowed_paths'))),
      allowed_destinations: splitLines(String(form.get('allowed_destinations'))),
    }
    if (!edits.allowed_tools.length) { setError('Allow at least one tool.'); return }
    if (edits.allowed_tools.some(tool => edits.forbidden_tools.includes(tool))) {
      setError('A tool cannot be both allowed and forbidden.')
      return
    }
    setBusy(true)
    setError('')
    try {
      const confirmed = await api.confirmDraft(draft.draft_id, edits)
      setResult(confirmed)
      setStatus('Draft confirmed. Session created.')
      update({ ...draft, ...edits, status: 'confirmed', session_id: confirmed.session.session_id })
      onConfirmed()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not confirm the draft.')
    } finally { setBusy(false) }
  }

  async function reject() {
    setBusy(true)
    setError('')
    try {
      update(await api.rejectDraft(draft.draft_id))
      setStatus('Draft rejected.')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not reject the draft.')
    } finally { setBusy(false) }
  }

  return <section className="card governance-card" aria-label="Draft details">
    <div className="governance-heading"><h2>{draft.intent}</h2><span>{draft.status}</span></div>
    <p>{draft.summary}</p>
    <p>Draft expires {new Date(draft.expires_at).toLocaleString()}</p>
    {draft.items.length > 0 && <details>
      <summary>Original tool recommendations</summary>
      <ul>{draft.items.map(item => <li key={item.tool}>
        <strong>{item.tool}</strong> · {item.included ? item.requires_approval ? 'Approval required' : 'Included' : 'Excluded'} · {item.reason}
      </li>)}</ul>
    </details>}
    {pending ? <form onSubmit={confirm}>
      <p>Enter one item per line. Confirming creates a session with the permissions shown below.</p>
      <fieldset disabled={busy}>
        <legend>Session permissions</legend>
        <div className="governance-fields">
          {fields.map(field => <label key={field}>{scopeFields[field]}
            <textarea name={field} rows={3} defaultValue={draft[field].join('\n')} required={field === 'allowed_tools'} />
          </label>)}
        </div>
        <div className="governance-actions">
          <button className="governance-primary" type="submit">Confirm draft</button>
          <button type="button" onClick={() => void reject()}>Reject draft</button>
        </div>
      </fieldset>
    </form> : <dl className="governance-fields">
      {fields.map(field => <div key={field}><dt>{scopeFields[field]}</dt><dd>{draft[field].join(', ') || 'None'}</dd></div>)}
    </dl>}
    {error && <p role="alert">{error}</p>}
    {status && <p role="status">{status}</p>}
    {draft.session_id && <p>Session <a href={`/sessions/${draft.session_id}`}>{draft.session_id}</a></p>}
    {result && <details>
      <summary>Show intent token</summary>
      <p>Copy this token to the agent that will use the session. Keep it private. It expires {new Date(result.intent_token.expires_at).toLocaleString()}.</p>
      <textarea aria-label="Intent token" readOnly rows={4} value={result.intent_token.token} />
      <button type="button" onClick={() => setResult(null)}>Hide and clear token</button>
    </details>}
  </section>
}
