import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { api } from './api'
import type { Policy, PolicyInput, PolicyOperator, PolicyRule, RegisteredTool } from './types'
import './governance.css'

const operators: Record<PolicyOperator, string> = {
  equals: 'Equals', not_equals: 'Does not equal', contains: 'Contains',
  in: 'Is in', not_in: 'Is not in', matches: 'Matches pattern',
  greater_than: 'Greater than', less_than: 'Less than',
}

export function PoliciesPage() {
  const [policies, setPolicies] = useState<Policy[]>([])
  const [tools, setTools] = useState<RegisteredTool[]>([])
  const [loading, setLoading] = useState(true)
  const [listError, setListError] = useState('')
  const [toolError, setToolError] = useState('')
  const [refresh, setRefresh] = useState(0)
  const [loadedAt, setLoadedAt] = useState(0)

  useEffect(() => {
    let active = true
    Promise.allSettled([api.policies(), api.tools()]).then(([list, registry]) => {
      if (!active) return
      if (list.status === 'fulfilled') setPolicies(list.value)
      else setListError(list.reason.message)
      if (registry.status === 'fulfilled') setTools(registry.value)
      else setToolError(registry.reason.message)
      setLoadedAt(Date.now())
      setLoading(false)
    })
    return () => { active = false }
  }, [refresh])

  return <div className="governance-page">
    <section className="card governance-card">
      <div className="governance-heading">
        <h2>Current rules</h2>
        <button type="button" disabled={loading} onClick={() => {
          setLoading(true); setListError(''); setToolError(''); setRefresh(value => value + 1)
        }}>Refresh rules</button>
      </div>
      {loading && <p role="status">Loading rules…</p>}
      {listError && <p role="alert">{listError}</p>}
      {!loading && !listError && !policies.length && <p>No policies or pre-approvals.</p>}
      <ul className="governance-list">{policies.map(policy => <li key={policy.policy_id}>
        <h3>{policy.name}</h3>
        <p>{policy.owner === null ? 'Global' : 'Personal'} · {policy.effect === 'deny' ? 'Deny' : 'Pre-approval'} · {policy.tool_name ?? 'All tools'}</p>
        <p>{!policy.enabled ? 'Disabled' : policy.expires_at && +new Date(policy.expires_at) <= loadedAt ? 'Expired' : 'Enabled'}
          {policy.expires_at && ` · Expires ${new Date(policy.expires_at).toLocaleString()}`}</p>
        {policy.destination_pattern && <p>Destination pattern <code>{policy.destination_pattern}</code></p>}
        {policy.rules.length > 0 && <ul>{policy.rules.map((rule, index) =>
          <li key={index}><code>{rule.field}</code> {operators[rule.operator]} <code>{JSON.stringify(rule.value)}</code></li>,
        )}</ul>}
        {policy.owner !== null && <PolicyActions policy={policy}
          onChanged={updated => setPolicies(items => items.map(item => item.policy_id === updated.policy_id ? updated : item))}
          onDeleted={() => setPolicies(items => items.filter(item => item.policy_id !== policy.policy_id))} />}
      </li>)}</ul>
    </section>
    {toolError && <p role="alert">Could not load registered tools: {toolError}</p>}
    <PolicyForm tools={tools} onCreated={policy => setPolicies(items => [
      policy, ...items.filter(item => item.policy_id !== policy.policy_id),
    ])} />
  </div>
}

/** Disable or delete one of the caller's own rules (ASGP-10). Global rules are an admin's. */
function PolicyActions({ policy, onChanged, onDeleted }: {
  policy: Policy
  onChanged: (policy: Policy) => void
  onDeleted: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [confirming, setConfirming] = useState(false)
  const [error, setError] = useState('')
  async function run(action: () => Promise<void>) {
    setBusy(true)
    setError('')
    try { await action() } catch (err) {
      setError(err instanceof Error ? err.message : 'The change was not saved.')
    } finally { setBusy(false) }
  }
  return <div className="governance-actions">
    {policy.enabled && <button type="button" disabled={busy}
      onClick={() => void run(async () => onChanged(await api.disablePolicy(policy.policy_id)))}>
      Disable {policy.name}</button>}
    {confirming
      ? <>
        <button type="button" disabled={busy}
          onClick={() => void run(async () => { await api.deletePolicy(policy.policy_id); onDeleted() })}>
          Confirm delete {policy.name}</button>
        <button type="button" disabled={busy} onClick={() => setConfirming(false)}>Keep it</button>
      </>
      : <button type="button" disabled={busy} onClick={() => setConfirming(true)}>Delete {policy.name}</button>}
    {error && <p role="alert">{error}</p>}
  </div>
}

function PolicyForm({ tools, onCreated }: {
  tools: RegisteredTool[]
  onCreated: (policy: Policy) => void
}) {
  const [effect, setEffect] = useState<PolicyInput['effect']>('deny')
  const [ruleIds, setRuleIds] = useState([0])
  const [formRevision, setFormRevision] = useState(0)
  const nextRuleId = useRef(1)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const eligible = tools.filter(tool => tool.preapprovable)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const data = new FormData(form)
    const entry = (name: string) => String(data.get(name) ?? '').trim()
    setBusy(true)
    setError('')
    setMessage('')
    try {
      const name = entry('name')
      const toolName = entry('tool')
      let input: PolicyInput
      if (effect === 'deny') {
        const rules: PolicyRule[] = ruleIds.map((id, index) => {
          const operator = entry(`operator-${id}`) as PolicyOperator
          let value: unknown
          try { value = JSON.parse(entry(`value-${id}`)) }
          catch { throw new Error(`Rule ${index + 1} needs a valid JSON value. Put text in double quotes.`) }
          if ((operator === 'in' || operator === 'not_in') && !Array.isArray(value)) {
            throw new Error(`Rule ${index + 1} needs a JSON array for this operator.`)
          }
          return { field: entry(`field-${id}`), operator, value }
        })
        input = { name, effect, tool_name: toolName || null, rules }
      } else {
        const expires = new Date(entry('expires'))
        if (!Number.isFinite(+expires) || +expires <= Date.now()) throw new Error('Choose a future expiry.')
        const pattern = entry('destination')
        if (pattern.replaceAll('*', '').length < 3) throw new Error('Enter at least three destination characters besides *.')
        input = { name, effect, tool_name: toolName, destination_pattern: pattern, expires_at: expires.toISOString() }
      }
      const policy = await api.createPolicy(input)
      onCreated(policy)
      setFormRevision(revision => revision + 1)
      setRuleIds([0])
      setMessage(`Created ${policy.name}.`)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not create the rule.')
    } finally { setBusy(false) }
  }

  return <section className="card governance-card">
    <h2>Create a personal rule</h2>
    <form key={formRevision} onSubmit={submit}>
      <fieldset disabled={busy}>
        <legend>Rule details</legend>
        <div className="governance-fields">
          <label>Rule type<select value={effect} onChange={event => {
            setEffect(event.target.value === 'preapprove' ? 'preapprove' : 'deny')
            setRuleIds([0]); setError(''); setMessage('')
          }}><option value="deny">Deny policy</option><option value="preapprove">Expiring pre-approval</option></select></label>
          <label>Rule name<input name="name" required minLength={2} maxLength={120} pattern="[A-Z][A-Z0-9_]*" placeholder="BLOCK_EXTERNAL_WRITE" /></label>
        </div>
        {effect === 'deny' ? <>
          <label>Tool name (optional)<input name="tool" maxLength={120} placeholder="Leave blank for all tools" /></label>
          <p id="rule-value-help">All conditions must match. Fields refer to tool parameters. Use JSON for values: double quotes for text, brackets for lists, and plain numbers for quantities.</p>
          {ruleIds.map((id, index) => <fieldset key={id}>
            <legend>Condition {index + 1}</legend>
            <div className="governance-fields">
              <label>Field<input name={`field-${id}`} required maxLength={120} pattern={'[a-zA-Z][a-zA-Z0-9_.\\-]*'} placeholder="destination" /></label>
              <label>Operator<select name={`operator-${id}`}>{Object.entries(operators).map(([value, label]) =>
                <option key={value} value={value}>{label}</option>,
              )}</select></label>
              <label>Value<input name={`value-${id}`} required aria-describedby="rule-value-help" /></label>
            </div>
            {ruleIds.length > 1 && <button type="button" onClick={() => setRuleIds(ids => ids.filter(item => item !== id))}>Remove condition {index + 1}</button>}
          </fieldset>)}
          <button type="button" onClick={() => {
            const id = nextRuleId.current++
            setRuleIds(ids => [...ids, id])
          }}>Add condition</button>
        </> : <>
          <div className="governance-fields">
            <label>Pre-approvable tool<select name="tool" required defaultValue="">
              <option value="">Choose a tool</option>
              {eligible.map(tool => <option key={tool.name} value={tool.name}>{tool.name}</option>)}
            </select></label>
            <label>Destination pattern<input name="destination" required maxLength={200} placeholder="*@example.org" /></label>
            <label>Expires (local time)<input name="expires" type="datetime-local" required /></label>
          </div>
          {!eligible.length && <p>No pre-approvable tools are available.</p>}
        </>}
        <div className="governance-actions">
          <button className="governance-primary" type="submit" disabled={effect === 'preapprove' && !eligible.length}>
            {effect === 'deny' ? 'Create deny policy' : 'Create pre-approval'}
          </button>
        </div>
      </fieldset>
    </form>
    {error && <p role="alert">{error}</p>}
    {message && <p role="status">{message}</p>}
  </section>
}
