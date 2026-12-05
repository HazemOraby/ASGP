import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import { Activity, BarChart3, Bell, CheckCircle2, ChevronRight, FileKey2, Gauge, LayoutDashboard, Menu, RefreshCw, Search, ShieldCheck, SlidersHorizontal, TriangleAlert, X, XCircle } from 'lucide-react'
import { api, clearLegacyKeys } from './api'
import type { Approval, AuditEvent, AuditVerification, EvaluationReport, Finding, PipelineMetrics, RiskChange, Session } from './types'
import { ApprovalPage } from './ApprovalPage'
import { IntentDraftsPage } from './IntentDraftsPage'
import { PoliciesPage } from './PoliciesPage'
import { ResearchPage } from './ResearchPage'
import './App.css'
import './dashboard.css'

type View='overview'|'sessions'|'approvals'|'drafts'|'policies'|'research'
type Theme='system'|'light'|'dark'
const routes:Record<View,string>={overview:'/',sessions:'/sessions',approvals:'/approvals',drafts:'/intent-drafts',policies:'/policies',research:'/research'}
const titles: Record<View, string> = {
  overview: 'Command center', sessions: 'Agent sessions', approvals: 'Human approvals',
  drafts: 'Intent Drafts', policies: 'Policies & Pre-approvals', research: 'Research evaluation',
}
function currentRoute():{view:View;session:string;event:string}{
  const parts=window.location.pathname.split('/').filter(Boolean)
  const view = (Object.keys(routes) as View[]).find(name => routes[name] === `/${parts[0] ?? ''}`) ?? 'overview'
  return {view,session:view==='sessions'?parts[1]||'':'',event:parts[0]==='events'?parts[1]||'':''}
}
const reasonText:Record<string,string>={TOOL_NOT_ALLOWED:'Tool is outside the session permissions.',TOOL_FORBIDDEN:'Tool is explicitly forbidden by the intent anchor.',PATH_OUTSIDE_BOUNDARY:'The requested path is outside the approved workspace.',DESTINATION_NOT_ALLOWED:'The external destination is not trusted.',PROMPT_INJECTION:'The content contains instructions that may redirect the agent.',SCOPE_CREEP:'The action sequence is moving beyond the original task.',HIGH_RISK:'The combined risk exceeds the safe execution threshold.'}
const humanize=(value:string)=>reasonText[value]||value.toLowerCase().replaceAll('_',' ').replace(/^./,c=>c.toUpperCase())
const short=(value:string,n=8)=>value.slice(0,n)
const timeAgo=(date:string)=>{const seconds=Math.max(0,Math.floor((Date.now()-new Date(date).getTime())/1000));if(seconds<60)return `${seconds}s ago`;if(seconds<3600)return `${Math.floor(seconds/60)}m ago`;if(seconds<86400)return `${Math.floor(seconds/3600)}h ago`;return `${Math.floor(seconds/86400)}d ago`}

interface Snapshot{sessions:Session[];approvals:Approval[];events:AuditEvent[];risk:Record<string,RiskChange[]>;findings:Record<string,Finding[]>;verification:Record<string,AuditVerification>;metrics:PipelineMetrics}
const empty:Snapshot={sessions:[],approvals:[],events:[],risk:{},findings:{},verification:{},metrics:{}}

const SignOutContext=createContext<()=>Promise<void>>(async()=>{})

function App(){
  const [theme,setTheme]=useState<Theme>(()=>{const saved=localStorage.getItem('asgp.theme');return saved==='light'||saved==='dark'?saved:'system'})
  useEffect(()=>{if(theme==='system') document.documentElement.removeAttribute('data-theme'); else document.documentElement.dataset.theme=theme;localStorage.setItem('asgp.theme',theme)},[theme])
  const [view,setView]=useState<View>(()=>currentRoute().view),[data,setData]=useState<Snapshot>(empty),[loading,setLoading]=useState(true),[error,setError]=useState(''),[selectedSession,setSelectedSession]=useState<string>(()=>currentRoute().session),[selectedEvent,setSelectedEvent]=useState<AuditEvent|null>(null),[busy,setBusy]=useState(''),[menu,setMenu]=useState(false)
  const [evaluation,setEvaluation]=useState<EvaluationReport|null>(null)
  const onSignOut=useContext(SignOutContext)
  const load=useCallback(async(silent=false)=>{if(!silent)setLoading(true);try{const [sessions,approvals,metrics]=await Promise.all([api.sessions(),api.approvals(),api.metrics()]);const details=await Promise.all(sessions.map(async session=>{const [events,risk,findings,verification]=await Promise.all([api.audit(session.session_id),api.risk(session.session_id),api.findings(session.session_id),api.verifyAudit(session.session_id)]);return{session:session.session_id,events,risk,findings,verification}}));const snapshot:Snapshot={sessions,approvals,metrics,events:details.flatMap(x=>x.events).sort((a,b)=>+new Date(b.created_at)-+new Date(a.created_at)),risk:{},findings:{},verification:{}};details.forEach(x=>{snapshot.risk[x.session]=x.risk;snapshot.findings[x.session]=x.findings;snapshot.verification[x.session]=x.verification});setData(snapshot);setError('');setSelectedSession(current=>current||sessions[0]?.session_id||'')}catch(err){setError(err instanceof Error?err.message:'Dashboard could not reach the gateway')}finally{setLoading(false)}},[])
  // oxlint-disable-next-line react/set-state-in-effect -- initial fetch synchronizes external API state
  useEffect(()=>{void load(true);const onFocus=()=>void load(true);const onVisible=()=>{if(!document.hidden)void load(true)};window.addEventListener('focus',onFocus);document.addEventListener('visibilitychange',onVisible);const timer=window.setInterval(()=>{if(!document.hidden)void load(true)},30000);return()=>{window.clearInterval(timer);window.removeEventListener('focus',onFocus);document.removeEventListener('visibilitychange',onVisible)}},[load])
  useEffect(()=>{
    if(view!=='approvals'&&data.approvals.length===0)return
    let cancelled=false
    const refreshApprovals=async()=>{
      if(document.hidden)return
      try{
        const approvals=await api.approvals()
        if(cancelled)return
        const missing=[...new Set(approvals.filter(approval=>!data.events.some(event=>event.action_id===approval.action_id&&event.session_id===approval.session_id&&event.outcome==='ESCALATE')).map(approval=>approval.session_id))]
        const audit=await Promise.all(missing.map(id=>api.audit(id)))
        if(cancelled)return
        setData(current=>({...current,approvals,events:missing.length?[...current.events.filter(event=>!missing.includes(event.session_id)),...audit.flat()].sort((a,b)=>+new Date(b.created_at)-+new Date(a.created_at)):current.events}))
      }catch(err){if(!cancelled)setError(err instanceof Error?err.message:'Approval queue could not be refreshed')}
    }
    const timer=window.setInterval(()=>void refreshApprovals(),5000)
    return()=>{cancelled=true;window.clearInterval(timer)}
  },[view,data.approvals.length,data.events])
  useEffect(()=>{const onPop=()=>{const route=currentRoute();setView(route.view);setSelectedSession(route.session);setSelectedEvent(data.events.find(e=>e.event_id===route.event)||null)};window.addEventListener('popstate',onPop);return()=>window.removeEventListener('popstate',onPop)},[data.events])
  useEffect(()=>{fetch('/evaluation-results.json').then(response=>response.ok?response.json():Promise.reject(new Error('Evaluation report unavailable'))).then(result=>setEvaluation(result as EvaluationReport)).catch(()=>setEvaluation(null))},[])
  const resolve=async(approval:Approval,resolution:'approved'|'rejected')=>{setBusy(approval.approval_id);try{await api.resolveApproval(approval.approval_id,resolution);await load(true)}catch(err){setError(err instanceof Error?err.message:'Approval could not be resolved')}finally{setBusy('')}}
  const pending=data.approvals.length,blocked=data.events.filter(x=>x.outcome==='BLOCK').length,verified=Object.values(data.verification),auditValid=verified.length>0&&verified.every(x=>x.valid),active=data.sessions.filter(x=>x.status==='active').length
  const nav=(next:View)=>{window.history.pushState({},'',routes[next]);setView(next);setSelectedEvent(null);setMenu(false)}
  const chooseSession=(id:string)=>{window.history.pushState({},'',`/sessions/${encodeURIComponent(id)}`);setSelectedSession(id)}
  const chooseEvent=(event:AuditEvent)=>{window.history.pushState({},'',`/events/${encodeURIComponent(event.event_id)}`);setSelectedEvent(event)}
  const closeEvent=()=>{window.history.pushState({},'',routes[view]);setSelectedEvent(null)}
  const routeEvent=data.events.find(e=>e.event_id===currentRoute().event)
  return <div className="app-shell">
    <aside className={menu?'sidebar open':'sidebar'}><div className="brand"><img className="brand-logo" src="/asgp-logo.png" alt="ASGP logo"/><span>ASGP</span><button className="close-menu" onClick={()=>setMenu(false)} aria-label="Close menu"><X size={19}/></button></div><nav aria-label="Main navigation"><button onClick={()=>nav('overview')} className={`nav-item ${view==='overview'?'active':''}`}><LayoutDashboard size={18}/> Command center</button><button onClick={()=>nav('sessions')} className={`nav-item ${view==='sessions'?'active':''}`}><Activity size={18}/> Sessions <span className="nav-count">{data.sessions.length}</span></button><button onClick={()=>nav('approvals')} className={`nav-item ${view==='approvals'?'active':''}`}><Bell size={18}/> Approvals <span className="nav-count accent">{pending}</span></button><button onClick={()=>nav('drafts')} className={`nav-item ${view==='drafts'?'active':''}`}><FileKey2 size={18}/> Intent Drafts</button><button onClick={()=>nav('policies')} className={`nav-item ${view==='policies'?'active':''}`}><ShieldCheck size={18}/> Policies &amp; Pre-approvals</button><button onClick={()=>nav('research')} className={`nav-item ${view==='research'?'active':''}`}><BarChart3 size={18}/> Research</button></nav><details className="key-form"><summary>Account</summary><button onClick={()=>void onSignOut()}>Change key</button><button onClick={()=>void onSignOut()}>Sign out</button></details><div className="system-state"><span className={`status-dot ${error?'offline':''}`}/> {error?'Gateway unavailable':'Gateway connected'}<strong>{error?'Fail-closed state':'All controls active'}</strong></div></aside>
    <aside className={menu?'sidebar open':'sidebar'}><div className="brand"><img className="brand-logo" src="/asgp-logo.png" alt="ASGP logo"/><span>ASGP</span><button className="close-menu" onClick={()=>setMenu(false)} aria-label="Close menu"><X size={19}/></button></div><nav aria-label="Main navigation"><button onClick={()=>nav('overview')} className={`nav-item ${view==='overview'?'active':''}`}><LayoutDashboard size={18}/> Command center</button><button onClick={()=>nav('sessions')} className={`nav-item ${view==='sessions'?'active':''}`}><Activity size={18}/> Sessions <span className="nav-count">{data.sessions.length}</span></button><button onClick={()=>nav('approvals')} className={`nav-item ${view==='approvals'?'active':''}`}><Bell size={18}/> Approvals <span className="nav-count accent">{pending}</span></button><button onClick={()=>nav('drafts')} className={`nav-item ${view==='drafts'?'active':''}`}><FileKey2 size={18}/> Intent Drafts</button><button onClick={()=>nav('policies')} className={`nav-item ${view==='policies'?'active':''}`}><ShieldCheck size={18}/> Policies &amp; Pre-approvals</button><button onClick={()=>nav('research')} className={`nav-item ${view==='research'?'active':''}`}><BarChart3 size={18}/> Research</button></nav><form className="key-form" onSubmit={e=>{e.preventDefault();const input=(e.currentTarget.elements.namedItem('apiKey') as HTMLInputElement);setApiKey(input.value.trim());setKeyRevision(value=>value+1);void load()}}><label htmlFor="apiKey">Dashboard API key</label><input id="apiKey" name="apiKey" type="password" autoComplete="off" defaultValue={getApiKey()} placeholder="your own user key" title="The dashboard shows only the sessions, approvals and audit data owned by this key."/><button type="submit" >Save key</button></form><div className="system-state"><span className={`status-dot ${error?'offline':''}`}/> {error?'Gateway unavailable':'Gateway connected'}<strong>{error?'Fail-closed state':'All controls active'}</strong></div></aside>
    <main><header className="topbar"><button className="menu-button" onClick={()=>setMenu(true)} aria-label="Open menu"><Menu/></button><div><p className="eyebrow">SECURITY OPERATIONS</p><h1>{titles[view]}</h1></div><div className="topbar-actions"><label className="theme-control">Theme<select aria-label="Theme" value={theme} onChange={event=>setTheme(event.target.value as Theme)}><option value="system">System</option><option value="light">Light</option><option value="dark">Dark</option></select></label><button className="live-pill" onClick={()=>void load()}><span className={`status-dot ${error?'offline':''}`}/>{loading?'Syncing…':'Refresh · 30s'} <RefreshCw size={13}/></button></div></header>
      {error&&<div className="error-banner"><TriangleAlert size={17}/><div><strong>Live data unavailable</strong><span>{error}. Start the FastAPI service on port 8000, then retry.</span></div><button onClick={()=>void load()}>Retry</button></div>}
      {loading&&<p role="status">Loading dashboard data…</p>}
      {!loading&&error&&<p role="alert">Showing the last available data. Refresh to retry.</p>}
      {view==='overview'&&<Overview data={data} active={active} pending={pending} blocked={blocked} auditValid={auditValid} loading={loading} offline={Boolean(error)} onEvent={chooseEvent} onNavigate={nav}/>}
      {view==='sessions'&&<Sessions data={data} selected={selectedSession} onSelect={chooseSession} onEvent={chooseEvent}/>}
      {view==='approvals'&&<ApprovalPage approvals={data.approvals} events={data.events} busy={busy} onResolve={resolve}/>}
      {view==='drafts'&&<IntentDraftsPage key={0} onConfirmed={()=>void load(true)}/>}
      {view==='policies'&&<PoliciesPage key={0}/>}
      {view==='research'&&<ResearchPage report={evaluation}/>}
    </main>
    {(selectedEvent||routeEvent)&&<EventDrawer event={(selectedEvent||routeEvent)!} findings={data.findings[(selectedEvent||routeEvent)!.session_id]||[]} onClose={closeEvent}/>}
  </div>
}

function Overview({data,active,pending,blocked,auditValid,loading,offline,onEvent,onNavigate}:{data:Snapshot;active:number;pending:number;blocked:number;auditValid:boolean;loading:boolean;offline:boolean;onEvent:(x:AuditEvent)=>void;onNavigate:(x:View)=>void}){
  const eventCount=data.events.length,hasSessions=data.sessions.length>0,unknown=loading||offline||!hasSessions
  const posture=hasSessions?Math.max(0,Math.round(100-data.sessions.reduce((n,s)=>n+s.risk_score,0)/data.sessions.length)):null
  const auditLabel=offline?'Unavailable':!hasSessions?'No sessions':auditValid?'Valid':'Broken'
  return <>{<section className="hero-panel"><div><p className="eyebrow">CURRENT POSTURE</p><h2>{offline?'Live security status unavailable.':!hasSessions?'No agent sessions to assess.':auditValid?'Agent activity is protected and traceable.':'Audit integrity needs immediate attention.'}</h2><p>Every integrated tool call is checked before execution, explained, and added to a tamper-evident audit chain.</p></div><div className="posture-score"><span>{unknown?'—':posture}</span><small>{unknown?'': '/ 100'}</small><p>{unknown?'Unknown':posture!>69?'Protected':posture!>39?'Elevated':'Critical'}</p></div></section>}
    <section className="stats-grid"><Metric icon={<ShieldCheck size={18}/>} tone="safe" label="Active sessions" value={unknown?'-':String(active)} note={`${data.sessions.filter(s=>s.risk_score<40).length} low-risk`}/><Metric icon={<Bell size={18}/>} tone="warn" label="Needs review" value={unknown?'-':String(pending)} note="Human decision required"/><Metric icon={<TriangleAlert size={18}/>} tone="danger" label="Blocked actions" value={unknown?'-':String(blocked)} note="Execution prevented"/><Metric icon={auditValid?<CheckCircle2 size={18}/>:<XCircle size={18}/>} tone={auditValid?'safe':'danger'} label="Audit integrity" value={auditLabel} note={unknown?'Live verification unavailable':`${eventCount} events checked`}/></section>
    <section className="overview-grid"><section className="activity-card"><div className="section-heading"><div><p className="eyebrow">DECISION STREAM</p><h2>Recent activity</h2></div><button onClick={()=>onNavigate('sessions')}>Inspect sessions <ChevronRight size={14}/></button></div>{data.events.length?<div className="event-list">{data.events.slice(0,6).map(event=><EventRow event={event} key={event.event_id} onClick={()=>onEvent(event)}/>)}</div>:<Empty icon={<Search/>} title="No decisions yet" text="Verified tool calls will appear here in real time."/>}</section><RiskPanel sessions={data.sessions}/></section>
  </>
}

function Sessions({data,selected,onSelect,onEvent}:{data:Snapshot;selected:string;onSelect:(id:string)=>void;onEvent:(x:AuditEvent)=>void}){const session=data.sessions.find(x=>x.session_id===selected)||data.sessions[0];if(!session)return <Empty icon={<Activity/>} title="No sessions found" text="Create an agent session through the API to begin monitoring."/>;const events=data.events.filter(x=>x.session_id===session.session_id),risk=data.risk[session.session_id]||[],verify=data.verification[session.session_id];return <div className="sessions-layout"><section className="session-list card"><div className="section-heading"><div><p className="eyebrow">REGISTERED</p><h2>Sessions</h2></div><span>{data.sessions.length}</span></div>{data.sessions.map(item=><button key={item.session_id} onClick={()=>onSelect(item.session_id)} className={item.session_id===session.session_id?'session-option selected':'session-option'}><span className={`risk-orb risk-${item.risk_score>69?'high':item.risk_score>39?'medium':'low'}`}>{item.risk_score}</span><span><strong>{short(item.session_id)}</strong><small>{item.intent}</small></span><ChevronRight size={16}/></button>)}</section><div className="session-detail"><section className="detail-head card"><div><div className="title-line"><h2>Session {short(session.session_id)}</h2><span className={`state ${session.status}`}>{session.status}</span></div><p>{session.intent}</p></div><div className={`audit-seal ${verify?.valid?'valid':'invalid'}`}>{verify?.valid?<CheckCircle2/>:<TriangleAlert/>}<span><small>AUDIT CHAIN</small><strong>{verify?.valid?'Verified':'Not verified'}</strong></span></div></section><section className="policy-grid"><Info label="Allowed tools" value={session.allowed_tools.join(', ')||'None'}/><Info label="Forbidden tools" value={session.forbidden_tools.join(', ')||'None'}/><Info label="Anchor version" value={`v${session.anchor_version}`}/><Info label="Anchor hash" value={`${short(session.intent_anchor_hash,12)}…`} mono/></section><section className="risk-history card"><div className="section-heading"><div><p className="eyebrow">SESSION MEMORY</p><h2>Risk history</h2></div><strong>{session.risk_score}/100</strong></div>{risk.length?<div className="risk-bars">{risk.map((point,i)=><div className="risk-column" key={`${point.action_id}-${i}`} title={`${point.reason}: ${point.new_score}`}><span style={{height:`${Math.max(5,point.new_score)}%`}}/><small>{point.new_score}</small></div>)}</div>:<Empty icon={<Gauge/>} title="No risk changes" text="This session has not made a governed tool call."/>}</section><section className="activity-card"><div className="section-heading"><div><p className="eyebrow">SESSION EVENTS</p><h2>Decision history</h2></div></div>{events.length?events.map(event=><EventRow event={event} key={event.event_id} onClick={()=>onEvent(event)}/>):<Empty icon={<FileKey2/>} title="Audit is empty" text="Events appear after this agent requests a tool."/>}</section></div></div>}


function EventDrawer({event,findings,onClose}:{event:AuditEvent;findings:Finding[];onClose:()=>void}){const contributing=findings.filter(f=>event.finding_codes.includes(f.code));useEffect(()=>{const handle=(e:KeyboardEvent)=>{if(e.key==="Escape")onClose()};window.addEventListener("keydown",handle);return()=>window.removeEventListener("keydown",handle)},[onClose]);return <div className="drawer-backdrop" onMouseDown={onClose}><aside className="drawer" onMouseDown={e=>e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Event details" tabIndex={-1} onKeyDown={e=>{if(e.key==="Escape")onClose()}}><div className="drawer-head"><div><span className={`decision ${event.outcome.toLowerCase()}`}>{event.outcome}</span><h2>{event.tool_name}</h2><p>Event #{event.sequence} · {new Date(event.created_at).toLocaleString()}</p></div><button onClick={onClose} aria-label="Close details"><X/></button></div><section><p className="eyebrow">PLAIN-LANGUAGE EXPLANATION</p><h3>{event.outcome==='BLOCK'?'ASGP stopped this tool before it could run.':event.outcome==='ESCALATE'?'ASGP paused this action for a human decision.':'ASGP allowed this action because all active checks passed.'}</h3>{event.reason_codes.map(code=><p className="reason" key={code}><TriangleAlert size={15}/><span><strong>{humanize(code)}</strong><small>{code}</small></span></p>)}</section>{contributing.length>0&&<section><p className="eyebrow">CONTRIBUTING FINDINGS</p>{contributing.map(f=><article className="finding" key={f.finding_id}><div><span className={`severity ${f.severity}`}>{f.severity}</span><strong>{humanize(f.code)}</strong></div><p>{f.evidence}</p><small>{Math.round(f.confidence*100)}% confidence · +{f.risk_delta} risk</small></article>)}</section>}<section><p className="eyebrow">SAFE PARAMETERS</p><pre>{JSON.stringify(event.safe_parameters,null,2)}</pre><small>Known secret fields are redacted by the gateway before storage.</small></section><section><p className="eyebrow">TECHNICAL TRACE</p><div className="trace"><Info label="Risk" value={`${event.risk_before} → ${event.risk_after}`}/><Info label="Entry hash" value={`${short(event.entry_hash,16)}…`} mono/><Info label="Previous hash" value={`${short(event.previous_hash,16)}…`} mono/></div><div className="timings">{Object.entries(event.stage_timings_ms).map(([name,value])=><span key={name}>{humanize(name)} <strong>{value.toFixed(1)} ms</strong></span>)}</div></section></aside></div>}

function Metric({icon,tone,label,value,note}:{icon:React.ReactNode;tone:string;label:string;value:string;note:string}){return <article><span className={`metric-icon ${tone}`}>{icon}</span><p>{label}</p><strong>{value}</strong><small>{note}</small></article>}
function EventRow({event,onClick}:{event:AuditEvent;onClick:()=>void}){return <button className="event" onClick={onClick}><span className={`decision ${event.outcome.toLowerCase()}`}>{event.outcome}</span><span><strong>{event.tool_name}</strong><p>{humanize(event.reason_codes[0]||'All checks passed')}</p></span><span className="event-meta"><small>{timeAgo(event.created_at)}</small><strong>{event.risk_after}</strong><ChevronRight size={14}/></span></button>}
function RiskPanel({sessions}:{sessions:Session[]}){const sorted=useMemo(()=>[...sessions].sort((a,b)=>b.risk_score-a.risk_score).slice(0,5),[sessions]);return <section className="risk-panel card"><div className="section-heading"><div><p className="eyebrow">EXPOSURE</p><h2>Session risk</h2></div><SlidersHorizontal size={16}/></div>{sorted.length?sorted.map(s=><div className="risk-row" key={s.session_id}><div><strong>{short(s.session_id)}</strong><small>{s.intent}</small></div><div className="risk-track"><span style={{width:`${s.risk_score}%`}}/></div><b>{s.risk_score}</b></div>):<Empty icon={<Gauge/>} title="No exposure" text="Session risk will be summarized here."/>}</section>}
function Info({label,value,mono=false}:{label:string;value:string;mono?:boolean}){return <div className="info"><small>{label}</small><strong className={mono?'mono':''}>{value}</strong></div>}
function Empty({icon,title,text}:{icon:React.ReactNode;title:string;text:string}){return <div className="empty-state"><span>{icon}</span><strong>{title}</strong><p>{text}</p></div>}
function SignInGate(){
  const [account,setAccount]=useState<string|null>(null)
  const [checking,setChecking]=useState(true)
  const [error,setError]=useState('')
  const [busy,setBusy]=useState(false)
  useEffect(()=>{
    clearLegacyKeys()
    let active=true
    const expired=()=>setAccount(null)
    window.addEventListener('asgp-signed-out',expired)
    void api.account().then(a=>{if(active)setAccount(a.name)}).catch(()=>{}).finally(()=>{if(active)setChecking(false)})
    return()=>{active=false;window.removeEventListener('asgp-signed-out',expired)}
  },[])
  const signOut=async()=>{try{await api.signOut();setAccount(null);setError('')}catch{setError('Sign out failed. Retry to end the server session.')}}
  if(checking)return <main className="card">Checking sign-in...</main>
  if(account)return <>{error&&<p role="alert">{error}</p>}<SignOutContext.Provider value={signOut}><App key={account}/></SignOutContext.Provider></>
  return <main className="card" style={{maxWidth:440,margin:'10vh auto',padding:32}}><h1>Sign in to ASGP</h1><p>Use your own user or administrator key. Only your data will be shown.</p><form onSubmit={async e=>{
    e.preventDefault();const input=e.currentTarget.elements.namedItem('apiKey') as HTMLInputElement
    const key=input.value;input.value='';setBusy(true);setError('')
    try{const result=await api.signIn(key);setAccount(result.name)}catch(err){setError(err instanceof Error?err.message:'Sign in failed')}finally{setBusy(false)}
  }}><label htmlFor="apiKey">API key</label><input id="apiKey" name="apiKey" type="password" autoComplete="off" required disabled={busy}/><button disabled={busy}>Sign in</button></form>{error&&<p role="alert">{error}</p>}</main>
}
export default SignInGate
