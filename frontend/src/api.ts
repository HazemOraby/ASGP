import type { Approval, ApprovalAction, AuditEvent, AuditVerification, ConfirmedIntent, DraftScope, Finding, IntentDraft, PipelineMetrics, Policy, PolicyInput, RegisteredTool, RiskChange, Session } from './types'

const BASE_URL = (import.meta.env.VITE_API_URL || '/api/v1').replace(/\/$/, '')
// Remove legacy secrets without reading them or falling back to build-time keys.
export function clearLegacyKeys(){
for (const storage of ['localStorage', 'sessionStorage'] as const) {
  try { window[storage].removeItem('asgp.apiKey') } catch { /* unavailable */ }
}
}
clearLegacyKeys()

export class ApiError extends Error {
  readonly status?: number
  constructor(message: string, status?: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function request<T>(path:string, init?:RequestInit):Promise<T>{
  const response=await fetch(`${BASE_URL}${path}`,{...init,credentials:'include',headers:{'Content-Type':'application/json','X-ASGP-Browser':'1',...init?.headers}})
  if (!response.ok) {
    if(response.status===401) window.dispatchEvent(new Event('asgp-signed-out'))
    let message = `Request failed (${response.status})`
    try {
      const { detail } = await response.json()
      if (typeof detail === 'string') message = detail
      if (Array.isArray(detail)) {
        message = detail.map(item => item?.msg).filter(msg => typeof msg === 'string').join('; ') || message
      }
    } catch { /* response was not JSON */ }
    throw new ApiError(message, response.status)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

export const api={
  account:()=>request<{name:string}>('/auth/session'),
  signIn:(key:string)=>request<{name:string}>('/auth/session',{method:'POST',body:JSON.stringify({key})}),
  signOut:()=>request<void>('/auth/session',{method:'DELETE'}),
  health:()=>request<{status:string}>('/health'),
  sessions:()=>request<Session[]>('/sessions'),
  approvals:()=>request<Approval[]>('/approvals'),
  metrics:()=>request<PipelineMetrics>('/metrics/pipeline'),
  audit:(id:string)=>request<AuditEvent[]>(`/audit/${id}`),
  verifyAudit:(id:string)=>request<AuditVerification>(`/audit/${id}/verify`,{method:'POST'}),
  risk:(id:string)=>request<RiskChange[]>(`/risk/${id}`),
  findings:(id:string)=>request<Finding[]>(`/findings/${id}`),
  approvalAction:(id:string)=>request<ApprovalAction>(`/approvals/${encodeURIComponent(id)}/action`),
  resolveApproval:(id:string,resolution:'approved'|'rejected')=>request<Approval>(`/approvals/${id}/resolve`,{method:'POST',body:JSON.stringify({resolution})}),
  drafts: () => request<IntentDraft[]>('/intents/drafts'),
  confirmDraft: (id: string, edits: DraftScope) => request<ConfirmedIntent>(
    `/intents/drafts/${encodeURIComponent(id)}/confirm`, { method: 'POST', body: JSON.stringify(edits) },
  ),
  rejectDraft: (id: string) => request<IntentDraft>(`/intents/drafts/${encodeURIComponent(id)}/reject`, { method: 'POST' }),
  policies: () => request<Policy[]>('/policies'),
  tools: () => request<RegisteredTool[]>('/tools'),
  createPolicy: (input: PolicyInput) => request<Policy>('/policies?scope=own', { method: 'POST', body: JSON.stringify(input) }),
  disablePolicy: (id: string) => request<Policy>(`/policies/${encodeURIComponent(id)}/disable`, { method: 'PUT' }),
  deletePolicy: (id: string) => request<void>(`/policies/${encodeURIComponent(id)}`, { method: 'DELETE' }),
}
