"""Generate the v4 class-diagram PlantUML sources from the code inventory.

Usage: python class_figs.py <inventory.json> <out_dir> [figure names...]
Packages are named after the Level 1 components (1.1 … 1.11). Class boxes come from the code
(see pumlgen.py); relationships and notes are written here by hand.
"""
import sys
from pathlib import Path

from pumlgen import LEGEND, Inventory, Puml

B = "backend/app/"
S = "sdk/asgp_sdk/"
G = "gateway/asgp_gateway/"

CLIENT = "#F3F8F2"
API = "#F4F8FD"
SERVICE = "#FBF9F1"
DATA = "#F7F4FA"

P11 = "1.1 Agent Integration (ToolGuard)"
P12 = "1.2 Web Dashboard"
P13 = "1.3 Authentication & Roles"
P14 = "1.4 REST API"
P15 = "1.5 Intent & Session Manager"
P16 = "1.6 Approval Manager"
P17 = "1.7 Verification Pipeline"
P18 = "1.8 Content Scanner"
P19 = "1.9 Registry & Policies"
P110 = "1.10 Audit & Monitoring"
P111 = "1.11 Data Store"


def notes(p, package, text):
    """Declare notes inside an already declared package (re-opening it keeps them next to their class)."""
    p.raw(f'package "{package}" {{')
    p.indent += 1
    p.raw(text)
    p.indent -= 1
    p.raw("}")


def grid(p, rows):
    """Hidden links that arrange classes in rows (left to right) and stack the rows."""
    for row in rows:
        for a, b in zip(row, row[1:]):
            p.raw(f"{a} -[hidden]right- {b}")
    for r1, r2 in zip(rows, rows[1:]):
        p.raw(f"{r1[0]} -[hidden]down- {r2[0]}")


# ------------------------------------------------------------------------------------------------
def fig_sdk_core(inv):
    p = Puml(inv, "Client tier — 1.1 Agent Integration (ToolGuard): SDK core (sdk/asgp_sdk)", direction="left to right direction")
    p.open(P11, "client", CLIENT)
    p.cls(S + "guard.py", "ToolGuard")
    p.cls(S + "guard.py", "GuardDecision")
    p.cls(S + "guard.py", "ApprovalClient")
    p.cls(S + "client.py", "Verifier")
    p.cls(S + "client.py", "ContentGuard")
    p.cls(S + "client.py", "ASGPClient", maxlen=74)
    p.cls(S + "signing.py", "Ed25519KeyPair")
    p.cls(S + "signing.py", "ActionSigner")
    p.module(S + "tools.py", "sdk_tools", "tools.py", maxlen=66)
    p.cls(S + "exceptions.py", "ASGPError")
    p.cls(S + "exceptions.py", "VerificationUnavailable")
    p.cls(S + "exceptions.py", "ActionBlocked")
    p.cls(S + "exceptions.py", "ApprovalRequired")
    p.cls(S + "exceptions.py", "ContentQuarantined")
    p.cls(S + "guard.py", "RunTerminated")
    p.close()
    p.raw("""
class "REST API (1.4)" as Rest <<server · /api/v1>>
ToolGuard o--> Verifier : verifier
ToolGuard o--> ContentGuard : content_guard
ToolGuard ..> ApprovalClient : wait / consume
ToolGuard ..> GuardDecision : «create»
ToolGuard ..> RunTerminated : «raise» at max_blocks
Verifier <|.. ASGPClient
ContentGuard <|.. ASGPClient
ApprovalClient <|.. ASGPClient
ASGPClient o--> ActionSigner : signer (optional)
Ed25519KeyPair ..> ActionSigner : signer()
sdk_tools ..> Verifier : protect_tool
sdk_tools ..> ContentGuard : guard_content
ASGPClient ..> VerificationUnavailable : «raise»
ASGPClient ..> Rest : HTTP + X-ASGP-Key · I.0, I.3
""")
    notes(p, P11, """
note bottom of ASGPClient
  The only path from the agent side to the server.
  POST /actions/verify · GET /approvals/{id} ·
  POST /approvals/{id}/consume · POST /content/ingress
end note
note bottom of ToolGuard
  check() never edits arguments. Any verifier error
  becomes BLOCK ASGP_UNAVAILABLE (fail closed).
end note
""")
    p.raw(LEGEND)
    return p


def fig_sdk_contracts(inv):
    p = Puml(inv, "Client tier — 1.1 Agent Integration (ToolGuard): SDK wire contracts (sdk/asgp_sdk/contracts.py)")
    p.open(P11, "client", CLIENT)
    for name in ("ActionRequest", "VerificationResult", "DecisionOutcome", "ApprovalResult", "ApprovalState",
                 "ContentIngressRequest", "ContentIngressResult", "ContentDisposition", "SecurityFindingResult"):
        p.cls(S + "contracts.py", name, alias="SdkActionRequest" if name == "ActionRequest" else None)
    p.close()
    p.raw("""
VerificationResult --> DecisionOutcome : outcome
ApprovalResult --> ApprovalState : status
ContentIngressResult --> ContentDisposition : disposition
ContentIngressResult *--> "0..*" SecurityFindingResult : findings
""")
    grid(p, [["SdkActionRequest", "VerificationResult", "ContentIngressRequest", "ContentIngressResult"],
             ["ApprovalResult", "DecisionOutcome", "ContentDisposition", "SecurityFindingResult"]])
    notes(p, P11, """
note bottom of SdkActionRequest
  Client-side mirror of the server model
  app.domain.actions.ActionRequest (1.7).
  intent_token carries the Ed25519 intent token.
end note
note bottom of ApprovalResult
  VerificationResult mirrors ActionVerification (1.7).
  decided_by is a plain string: rules, score, high_impact,
  session, judge, or user_policy (reason USER_PREAPPROVED)
  when an owner pre-approval allowed the call.
end note
""")
    p.raw(LEGEND)
    return p


def fig_adapters_gateway(inv):
    p = Puml(inv, "Client tier — 1.1 Agent Integration (ToolGuard): adapters and MCP gateway · 1.2 Web Dashboard",
             direction="left to right direction")
    p.open(P11, "client", CLIENT)
    p.raw("class ToolGuard <<guard.py · previous figure>>")
    p.cls(S + "adapters/langchain.py", "ASGPMiddleware", extends=False, maxlen=70)
    p.module(S + "adapters/langchain.py", "lc_mod", "adapters/langchain.py", funcs=("asgp_wrap_tool_call",), maxlen=58)
    p.cls(S + "adapters/raw.py", "GuardedToolbox", maxlen=70)
    p.module(S + "adapters/claude_agent.py", "ca_mod", "adapters/claude_agent.py", maxlen=66)
    p.cls(G + "gateway.py", "ASGPGateway", maxlen=70)
    p.cls(G + "gateway.py", "UpstreamClient", maxlen=70)
    p.cls(G + "gateway.py", "Route")
    p.module(G + "cli.py", "gw_cli", "cli.py (asgp-gateway)", maxlen=62)
    p.cls(G + "config.py", "GatewayConfig")
    p.cls(G + "config.py", "ASGPConnection")
    p.cls(G + "config.py", "UpstreamServer")
    p.cls(G + "config.py", "ToolPolicy")
    p.close()
    p.open(P12, "client", CLIENT)
    p.raw("""
class "frontend/src (React)" as Dash <<not class-based>> {
  {field} App.tsx — views: Command center, Sessions, Approvals, Research
  {field} api.ts — fetch wrapper; sends the user / admin key in X-ASGP-Key
  {field} types.ts — TypeScript types mirroring the REST models
}
note bottom of Dash
  React function components, so no class diagram.
  Pages for intent drafts and policies are not built yet.
end note
""")
    p.close()
    p.raw("""
class "AgentMiddleware" as LCBase <<langchain.agents.middleware>>
class "Protected Tool {abstract}" as PT <<external system>>
class "REST API (1.4)" as Rest <<server · /api/v1>>
LCBase <|-- ASGPMiddleware
ASGPMiddleware o--> ToolGuard : guard
lc_mod ..> ToolGuard : asgp_wrap_tool_call(guard)
GuardedToolbox o--> ToolGuard : guard
ca_mod ..> ToolGuard : hooks call check()
ASGPGateway o--> ToolGuard : guard
ASGPGateway o--> "1..*" UpstreamClient : upstreams
ASGPGateway *--> "0..*" Route : routes
gw_cli ..> ASGPGateway : «create»
gw_cli ..> GatewayConfig : load()
GatewayConfig *--> ASGPConnection : asgp
GatewayConfig *--> "1..*" UpstreamServer : upstreams
GatewayConfig *--> "0..*" ToolPolicy : tools
UpstreamClient ..> PT : MCP stdio / HTTP · I.7
GuardedToolbox ..> PT : in-process call · I.7
ToolGuard ..> Rest : via ASGPClient · I.0, I.3
Dash ..> Rest : fetch · I.0, I.1, I.2, I.4, I.5
""")
    notes(p, P11, """
note bottom of ASGPGateway
  MCP proxy: one MCP server towards the MCP client app,
  one MCP client per upstream server. scan_results
  defaults to true in GatewayConfig.
end note
""")
    p.raw(LEGEND)
    return p


def fig_auth(inv):
    p = Puml(inv, "API layer — 1.3 Authentication & Roles, and the server wiring used by 1.4 REST API")
    p.open(P13, "API layer", API)
    p.cls(B + "core/auth.py", "Role")
    p.cls(B + "core/auth.py", "Principal")
    p.cls(B + "core/auth.py", "AuthConfig")
    p.module(B + "core/auth.py", "auth_mod", "core/auth.py",
             consts=("API_KEY_HEADER", "DEV_PRINCIPAL", "AdminOnly", "HumanUser", "AgentOnly", "AgentOrUser"), maxlen=80)
    p.close()
    p.open(P14, "API layer", API)
    p.module(B + "main.py", "main_mod", "main.py", maxlen=52)
    p.module(B + "api/dependencies.py", "deps_mod", "api/dependencies.py",
             consts=("Services", "OwnedSession", "OwnedApproval"), maxlen=80)
    p.cls(B + "services/container.py", "ServiceContainer")
    p.cls(B + "services/container.py", "PipelineOptions")
    p.module(B + "services/container.py", "cont_mod", "services/container.py", funcs=("build_container",), maxlen=52)
    p.cls(B + "core/config.py", "Settings", maxlen=60)
    p.close()
    p.raw("""
class "routers api/*.py (next figure)" as Routers <<1.4>>
Principal --> Role : role
AuthConfig o--> "0..*" Principal : _keys (SHA-256 digest → principal)
auth_mod ..> AuthConfig : current_principal() reads app.state.auth
auth_mod ..> Principal : «create»
main_mod ..> AuthConfig : from_spec(mode, ASGP_API_KEYS)
main_mod ..> cont_mod : build_container()
main_mod ..> Settings : from_environment()
main_mod ..> Routers : include_router(prefix=/api/v1)
cont_mod ..> ServiceContainer : «create»
cont_mod ..> PipelineOptions
Settings ..> PipelineOptions
deps_mod ..> ServiceContainer : get_container()
deps_mod ..> auth_mod : HumanUser
Routers ..> auth_mod : role guards
Routers ..> deps_mod : Services, OwnedSession, OwnedApproval
""")
    notes(p, P13, """
note bottom of auth_mod
  require_roles() always adds Role.ADMIN. require_agent() does not:
  AgentOnly (verify_action, consume_approval) accepts Role.AGENT only,
  so no human key can act as the agent (FR-1.4, NFR-04). Its one
  exception is DEV_PRINCIPAL when auth_mode = disabled (development
  and tests; refused in production).
end note
""")
    notes(p, P14, """
note bottom of deps_mod
  Owner-check helpers: return the object only when
  session.owner == principal.name; any other human key, admin included,
  gets 404, and so does an unowned (legacy) session
  (FR-2.7, FR-3.3, FR-10.4, FR-12.2, FR-13.5).
end note
note bottom of ServiceContainer
  Composition root: one instance per app (app.state.container),
  shared by every router. Holds the store (1.11), governance (1.7),
  intents and intent_tokens (1.5).
end note
""")
    p.raw(LEGEND)
    return p


def fig_routers(inv):
    p = Puml(inv, "API layer — 1.4 REST API: routers (backend/app/api/*.py)", direction="left to right direction")
    p.open(P14, "API layer", API)
    guards = {
        "list_sessions": "HumanUser · own sessions only",
        "list_pending_approvals": "HumanUser · own sessions only",
        "get_approval": "AgentOrUser · a human key only as owner",
        "create_policy": "HumanUser · ?scope=global|own",
        "list_policies": "HumanUser · global + own",
    }
    for f, a in (("actions", "r_actions"), ("approvals", "r_approvals"), ("intents", "r_intents"), ("sessions", "r_sessions"),
                 ("security", "r_security"), ("tools", "r_tools"), ("agents", "r_agents"), ("policies", "r_policies"),
                 ("audit", "r_audit"), ("risk", "r_risk"), ("metrics", "r_metrics"), ("health", "r_health")):
        p.router(B + f"api/{f}.py", a, guard_overrides=guards)
    p.cls(B + "api/health.py", "HealthResponse")
    p.cls(B + "api/intents.py", "PublicKey")
    p.close()
    p.raw("""
class "GovernanceService" as GS <<1.7>>
class "IntentService · IntentTokenService" as IS <<1.5>>
class "InjectionDetector" as ID <<1.8>>
class "DatabaseStore" as Store <<1.11 · realises 1.6, 1.9, 1.10>>
r_actions ..> GS : verify(action, actor)
r_intents ..> IS : create_draft · confirm · reject · issue
r_security ..> ID : scan_text
r_sessions ..> Store : sessions, anchors
r_health ..> HealthResponse
r_intents ..> PublicKey
""")
    notes(p, P14, """
note bottom of r_security
  The sessions, approvals, tools, agents, policies, audit, risk, metrics and
  security (findings, session check) routers call DatabaseStore (1.11) directly:
  1.6, 1.9 and 1.10 have no service class of their own (one arrow drawn).
end note
""")
    p.raw(LEGEND.replace("endlegend", "  Router members: function · HTTP verb and path under /api/v1 · guard.\n  AdminOnly = admin; HumanUser = user or admin; AgentOnly = agent; AgentOrUser = any role.\n  OwnedSession / OwnedApproval = HumanUser who owns the session; anyone else gets 404.\nendlegend"))
    return p


def fig_intent(inv):
    p = Puml(inv, "Service layer — 1.5 Intent & Session Manager")
    p.open(P15, "service layer", SERVICE)
    p.cls(B + "services/intent_service.py", "IntentService")
    p.cls(B + "services/intent_service.py", "DraftNotFound", extends=False)
    p.cls(B + "services/intent_tokens.py", "IntentTokenService")
    p.cls(B + "services/intent_tokens.py", "TokenCheck")
    p.cls(B + "services/intent.py", "ScopeDrafter")
    p.cls(B + "services/intent.py", "RuleBasedScopeDrafter")
    p.cls(B + "services/intent.py", "ScopeProposal")
    p.cls(B + "services/judge.py", "OllamaScopeDrafter")
    p.cls(B + "services/judge.py", "DraftedTools")
    for n in ("IntentDraftCreate", "IntentDraft", "ScopeItem", "DraftStatus", "IntentDraftConfirm", "IntentToken", "ConfirmedIntent"):
        p.cls(B + "domain/intents.py", n)
    p.cls(B + "domain/sessions.py", "SessionCreate")
    p.cls(B + "domain/sessions.py", "Session")
    p.cls(B + "domain/sessions.py", "IntentAnchorUpdate")
    p.cls(B + "domain/sessions.py", "SessionStatus")
    p.close()
    p.raw("""
class "DatabaseStore" as Store <<1.11 Data Store>>
class "OllamaJudge" as OJ <<1.7 · services/judge.py>>
class "Local LLM" as LLM <<external system · Ollama>>
IntentService o--> Store : store
IntentService o--> ScopeDrafter : drafter
IntentService o--> IntentTokenService : tokens
IntentService ..> ConfirmedIntent : confirm()
IntentService ..> IntentDraft : create_draft()
IntentService ..> DraftNotFound : «raise»
IntentService ..> IntentDraftCreate
IntentService ..> IntentDraftConfirm
ScopeDrafter <|.. RuleBasedScopeDrafter
ScopeDrafter <|.. OllamaScopeDrafter
OllamaScopeDrafter o--> RuleBasedScopeDrafter : fallback
OllamaScopeDrafter o--> OJ : judge (HTTP client)
OJ ..> LLM : POST /api/chat · I.6
OllamaScopeDrafter ..> DraftedTools : parses JSON draft
RuleBasedScopeDrafter ..> ScopeProposal : «create»
ScopeProposal *--> "0..*" ScopeItem : items
IntentDraft *--> "0..*" ScopeItem : items
IntentDraft --> DraftStatus : status
IntentTokenService ..> IntentToken : issue(session)
IntentTokenService ..> TokenCheck : verify(token, session)
ConfirmedIntent *--> Session : session
ConfirmedIntent *--> IntentToken : intent_token
Session --> SessionStatus : status
""")
    notes(p, P15, """
note bottom of TokenCheck
  IntentTokenService: Ed25519 (cryptography). issue() signs sid,
  anchor hash (ah), version (ver), confirmed_by (cb), iat, exp and
  a unique jti. verify() is called by GovernanceService (1.7).
end note
note bottom of SessionStatus
  Session.owner: principal name of the user who created
  the session or confirmed its draft (FR-3.2); set by
  DatabaseStore.create_session(owner=…). None = legacy
  session that nobody can open.
end note
""")
    p.raw(LEGEND)
    return p


def fig_pipeline(inv):
    p = Puml(inv, "Service layer — 1.7 Verification Pipeline: orchestration, rules, signature, risk", direction="left to right direction")
    p.open(P17, "service layer", SERVICE)
    p.cls(B + "services/governance.py", "GovernanceService", maxlen=66)
    p.cls(B + "services/policy.py", "PermissionPolicy", maxlen=70)
    p.cls(B + "services/policy.py", "PolicyResult")
    p.cls(B + "services/risk.py", "RiskEngine", maxlen=70)
    p.cls(B + "services/risk.py", "RiskAssessment")
    p.cls(B + "services/risk.py", "DecisionLayer")
    p.cls(B + "services/crypto.py", "RequestCryptoVerifier", maxlen=70)
    p.cls(B + "services/crypto.py", "CryptoResult")
    p.cls(B + "services/behavior.py", "BehavioralAnalyzer", maxlen=70)
    p.cls(B + "services/behavior.py", "Activity")
    p.cls(B + "services/timing.py", "PipelineTimer")
    p.cls(B + "domain/actions.py", "ActionRequest")
    p.cls(B + "domain/actions.py", "ActionVerification")
    p.cls(B + "domain/decisions.py", "Decision")
    p.cls(B + "domain/decisions.py", "DecisionReason")
    p.cls(B + "domain/decisions.py", "DecisionType")
    p.cls(B + "domain/decisions.py", "RiskLevel")
    p.close()
    p.raw("""
class "IntentTokenService" as ITS <<1.5>>
class "IntentAlignmentService" as IAS <<1.7 · next figure>>
class "Judge" as JudgeP <<protocol · next figure>>
class "InjectionDetector" as ID <<1.8 Content Scanner>>
class "DatabaseStore" as Store <<1.11 Data Store>>
GovernanceService o--> Store : store
GovernanceService o--> PermissionPolicy : policy
GovernanceService o--> RiskEngine : risk
GovernanceService o--> RequestCryptoVerifier : crypto
GovernanceService o--> BehavioralAnalyzer : behavior
GovernanceService o--> IAS : alignment
GovernanceService o--> ID : injection
GovernanceService o--> ITS : intent_tokens
GovernanceService o--> JudgeP : judge (optional)
GovernanceService ..> PipelineTimer : «create» per call
GovernanceService ..> ActionRequest : verify(action)
GovernanceService ..> ActionVerification : «create»
PermissionPolicy ..> PolicyResult
RiskEngine ..> RiskAssessment
RiskAssessment ..> DecisionLayer : decided_by
RiskAssessment --> DecisionType : outcome
RequestCryptoVerifier ..> CryptoResult
BehavioralAnalyzer ..> Activity : recent activity
ActionVerification --> DecisionType : outcome
Decision *--> "0..*" DecisionReason : reasons
Decision --> DecisionType
Decision --> RiskLevel
""")
    notes(p, P17, """
note bottom of GovernanceService
  verify() order (pipe-and-filter, early exit): session → intent token → tool registry → request signature →
  rules (scope, boundaries, deny policies) → signals (alignment, injection, behaviour) → risk → floors →
  owner pre-approval → optional judge → record.
  _apply_preapproval: only for an ESCALATE decided by high_impact; needs a pre-approvable tool, the session
  owner's enabled, unexpired pre-approval whose pattern matches every destination (PermissionPolicy.preapproved;
  matching is the module function _pattern_matches: "*" is the only wildcard, no regular expression),
  session risk < 70 and no injection, behaviour or provider-failure finding; result ALLOW, reason
  USER_PREAPPROVED, decided_by user_policy (FR-7.10). It never changes a BLOCK.
end note
""")
    p.raw(LEGEND)
    return p


def fig_signals(inv):
    p = Puml(inv, "Service layer — 1.7 Verification Pipeline: alignment providers and local LLM judge")
    p.open(P17, "service layer", SERVICE)
    p.cls(B + "services/ai.py", "IntentAlignmentService", maxlen=70)
    p.cls(B + "services/ai.py", "AIProvider", maxlen=70)
    p.cls(B + "services/ai.py", "MockProvider", maxlen=70)
    p.cls(B + "services/ai.py", "AlignmentContext")
    p.cls(B + "services/ai.py", "AlignmentResult")
    p.cls(B + "services/embeddings.py", "EmbeddingAlignmentProvider", maxlen=70)
    p.cls(B + "services/embeddings.py", "Encoder")
    p.cls(B + "services/embeddings.py", "HashingEncoder")
    p.cls(B + "services/embeddings.py", "SentenceTransformerEncoder")
    p.module(B + "services/embeddings.py", "emb_mod", "services/embeddings.py", funcs=("build_alignment_provider", "describe_call", "effect_of", "cosine"), maxlen=62)
    p.cls(B + "services/judge.py", "Judge", maxlen=70)
    p.cls(B + "services/judge.py", "OllamaJudge", maxlen=70)
    p.cls(B + "services/judge.py", "JudgeRequest")
    p.cls(B + "services/judge.py", "JudgeVerdict")
    p.module(B + "services/judge.py", "judge_mod", "services/judge.py", funcs=("build_judge", "build_user_message", "parse_verdict"), maxlen=62)
    p.close()
    p.raw("""
class "Local LLM" as LLM <<external system · Ollama>>
IntentAlignmentService o--> AIProvider : provider
AIProvider <|.. MockProvider : lexical
AIProvider <|.. EmbeddingAlignmentProvider : hashing /\\nsentence-transformers
EmbeddingAlignmentProvider o--> Encoder : encoder
Encoder <|.. HashingEncoder
Encoder <|.. SentenceTransformerEncoder
AIProvider ..> AlignmentContext
AIProvider ..> AlignmentResult
emb_mod ..> EmbeddingAlignmentProvider : «create»
emb_mod ..> MockProvider : «create»
Judge <|.. OllamaJudge
judge_mod ..> OllamaJudge : «create»
Judge ..> JudgeRequest
Judge ..> JudgeVerdict
OllamaJudge ..> LLM : POST /api/chat, JSON · I.6
""")
    notes(p, P17, """
note bottom of JudgeVerdict
  OllamaJudge receives only the signed intent, the scope, the tool,
  the arguments and earlier calls (names and arguments). Never
  untrusted content. An error or invalid JSON keeps ESCALATE.
end note
""")
    p.raw(LEGEND)
    return p


def fig_scanner(inv):
    p = Puml(inv, "Service layer — 1.8 Content Scanner")
    p.open(P18, "service layer", SERVICE)
    p.cls(B + "services/injection.py", "InjectionDetector", maxlen=70)
    for n in ("ContentScanRequest", "ContentScanResult", "ContentIngressRequest", "ContentIngressResult", "ContentDisposition",
              "SecurityFinding", "FindingKind", "FindingSeverity"):
        p.cls(B + "domain/security.py", n)
    p.close()
    p.raw("""
class "GovernanceService" as GS <<1.7>>
class "api/security.py" as RS <<router · 1.4>>
GS o--> InjectionDetector : injection (call arguments)
RS ..> InjectionDetector : POST /content/scan ·\\nPOST /content/ingress
RS ..> ContentScanRequest
RS ..> ContentIngressResult
InjectionDetector ..> ContentScanResult : scan_text()
InjectionDetector ..> SecurityFinding : analyze_parameters()
ContentScanResult *--> "0..*" SecurityFinding
ContentIngressResult *--> "0..*" SecurityFinding
ContentIngressResult --> ContentDisposition
SecurityFinding --> FindingKind
SecurityFinding --> FindingSeverity
""")
    notes(p, P18, """
note bottom of InjectionDetector
  Five regex patterns (PATTERNS): INSTRUCTION_OVERRIDE,
  AUTHORITY_IMPERSONATION, DATA_EXFILTRATION_INSTRUCTION,
  HIDDEN_ACTION_REQUEST, LONG_ENCODED_PAYLOAD.
  /content/ingress returns quarantined + no safe content
  when any pattern matches (fail closed).
end note
""")
    p.raw(LEGEND)
    return p


def fig_approval_registry(inv):
    p = Puml(inv, "Service layer — 1.6 Approval Manager and 1.9 Registry & Policies")
    p.open(P16, "service layer", SERVICE)
    for n in ("Approval", "ApprovalStatus", "ApprovalResolution", "ApprovalResolve", "ApprovalConsume"):
        p.cls(B + "domain/approvals.py", n)
    p.close()
    p.open(P19, "service layer", SERVICE)
    p.cls(B + "domain/tools.py", "ToolDefinition", maxlen=70)
    p.cls(B + "domain/tools.py", "ToolSensitivity")
    p.cls(B + "domain/tools.py", "ToolCategory")
    p.cls(B + "domain/agents.py", "AgentCreate")
    p.cls(B + "domain/agents.py", "AgentIdentity")
    p.cls(B + "domain/agents.py", "AgentStatus")
    p.cls(B + "domain/policies.py", "PolicyCreate")
    p.cls(B + "domain/policies.py", "Policy")
    p.cls(B + "domain/policies.py", "PolicyRule")
    p.cls(B + "domain/policies.py", "PolicyOperator")
    p.cls(B + "domain/policies.py", "PolicyEffect")
    p.cls(B + "domain/policies.py", "PolicyScope")
    p.close()
    p.raw("""
class "DatabaseStore" as Store <<1.11 Data Store>>
class "PermissionPolicy" as PP <<1.7 · services/policy.py>>
class "api/approvals.py" as RA <<router · 1.4>>
class "api/tools.py · agents.py · policies.py" as RR <<routers · 1.4>>
Approval --> ApprovalStatus : status
ApprovalResolve --> ApprovalResolution : resolution
RA ..> Approval
RA ..> ApprovalResolve
RA ..> ApprovalConsume
RA ..> Store : list_pending_approvals · get_approval ·\\nresolve_approval · consume_approval
ToolDefinition --> ToolSensitivity
ToolDefinition --> ToolCategory
AgentIdentity --> AgentStatus
PolicyCreate *--> "0..*" PolicyRule : rules
PolicyCreate --> PolicyEffect : effect
PolicyRule --> PolicyOperator : operator
RR ..> ToolDefinition
RR ..> AgentCreate
RR ..> PolicyCreate
RR ..> Store : register_tool · list_tools · create_agent · get_agent ·\\nrevoke_agent · create_policy · list_policies
RR ..> PolicyScope : ?scope
PP ..> Policy : evaluate(…) · preapproved(…)
PP ..> ToolDefinition : boundary parameters
""")
    notes(p, P16, """
note bottom of ApprovalStatus
  1.6 has no service class: it is realised by the approvals router
  and the DatabaseStore approval methods. consume_approval refuses
  an expired approval (409), and an approved approval that is not
  consumed by expires_at expires too (FR-9.3, state diagram).
end note
""")
    notes(p, P19, """
note bottom of PolicyOperator
  1.9 is realised by the tools / agents / policies routers and DatabaseStore.
  Policy.owner comes from the caller's key (None = global). A preapprove
  policy is always the caller's own, needs tool_name, destination_pattern
  and a future expires_at, has no rules, and is refused (422) for a tool
  that is not preapprovable. preapprovable can never be true for payment,
  delete, admin or critical tools: validate_preapprovable() calls the module
  function preapproval_permitted() (FR-4.3, FR-6.3, FR-6.4).
end note
""")
    p.raw(LEGEND)
    return p


def fig_audit(inv):
    p = Puml(inv, "Service layer — 1.10 Audit & Monitoring (with the shared core helpers)")
    p.open(P110, "service layer", SERVICE)
    p.cls(B + "domain/audit.py", "AuditEvent")
    p.cls(B + "domain/audit.py", "AuditVerification")
    p.cls(B + "domain/risk.py", "RiskChange")
    p.module(B + "core/canonical.py", "canon_mod", "core/canonical.py", stereo="module · shared", maxlen=64)
    p.module(B + "core/logging.py", "log_mod", "core/logging.py", stereo="module · shared", maxlen=64)
    p.raw("""
class "demo/evaluate.py" as eval_mod <<script · UC-13>> {
  {method} {static} +load_scenarios(path: Path): list[dict]
  {method} {static} +evaluate(mode: str = 'full'): dict
  {method} {static} +summarize(rows: list[dict]): dict
  {method} {static} +write_reports(full: dict, ablation: dict, output: Path): None
  {method} {static} +main(): None
}
""")
    p.close()
    p.raw("""
class "DatabaseStore" as Store <<1.11 Data Store>>
class "SecurityFinding" as SF <<1.8 · domain/security.py>>
class "api/audit.py · risk.py · security.py · metrics.py" as RM <<routers · 1.4>>
class "GovernanceService" as GS <<1.7>>
RM ..> Store : audit_for_session · verify_audit_chain ·\\nrisk_for_session · findings_for_session · pipeline_metrics
RM ..> AuditEvent
RM ..> AuditVerification
RM ..> RiskChange
RM ..> SF : GET /findings/{session_id}
Store ..> canon_mod : audit_entry_hash · action_digest ·\\nintent_anchor_digest
GS ..> log_mod : redact(parameters)
GS ..> canon_mod : action_digest
eval_mod ..> GS : labelled cases through\\nPOST /actions/verify (in-process app)
""")
    notes(p, P110, """
note bottom of AuditVerification
  1.10 has no service class: it is realised by the audit / risk /
  security / metrics routers and DatabaseStore.verify_audit_chain().
  The audit, risk and findings routes serve only the session owner
  (404 otherwise); pipeline metrics stay aggregate (FR-12.2, FR-13.5).
end note
note bottom of log_mod
  core/canonical.py (hashing, canonical JSON) and core/logging.py
  (secret redaction) are shared helpers used by 1.5, 1.7 and 1.11.
end note
""")
    p.raw(LEGEND)
    return p


def fig_orm(inv):
    p = Puml(inv, "Data layer — 1.11 Data Store: ORM models (backend/app/db/models.py)")
    p.open(P111, "data layer", DATA)
    p.cls(B + "db/models.py", "Base", stereo="DeclarativeBase · db/models.py")
    for n in ("SessionRecord", "IntentAnchorRecord", "IntentDraftRecord", "ToolRecord", "AgentRecord", "NonceRecord", "PolicyRecord",
              "ActionRecord", "DecisionRecord", "ApprovalRecord", "SecurityFindingRecord", "RiskChangeRecord", "AuditRecord", "AuditHeadRecord"):
        c = inv.klass(B + "db/models.py", n)
        table = next((a["value"].strip("'") for a in c["attrs"] if a["name"] == "__tablename__"), "?")
        p.cls(B + "db/models.py", n, stereo=f"orm · table {table}", extends=False)
    p.close()
    p.raw("""
Base <|-- SessionRecord
Base <|-- ToolRecord
Base <|-- AgentRecord
Base <|-- PolicyRecord
SessionRecord "1" *-- "1..*" IntentAnchorRecord : session_id «FK»
AgentRecord "1" *-- "0..*" NonceRecord : agent_id «FK»
ActionRecord "1" -- "1" DecisionRecord : action_id «FK»
SessionRecord "1" .. "0..*" ActionRecord : session_id
SessionRecord "1" .. "0..*" AuditRecord : session_id
SessionRecord "1" .. "0..1" AuditHeadRecord : session_id
SessionRecord "1" .. "0..*" SecurityFindingRecord : session_id
SessionRecord "1" .. "0..*" RiskChangeRecord : session_id
SessionRecord "1" .. "0..*" ApprovalRecord : session_id
SessionRecord "0..1" .. "0..1" IntentDraftRecord : session_id
ActionRecord "1" .. "0..1" ApprovalRecord : action_id
""")
    notes(p, P111, """
note bottom of NonceRecord
  All 14 record classes extend Base (four arrows drawn).
  Solid association = database foreign key; dotted = logical
  reference (indexed id column without a constraint).
  PolicyRecord.document (JSON) holds effect, tool_name and rules.
  Migration 0008 added sessions.owner (indexed), policies.owner,
  policies.expires_at and tools.preapprovable; the preapprove effect
  and its destination pattern live inside document.
end note
""")
    p.raw(LEGEND)
    return p


STORE_SECTIONS = {
    "sessions and intent anchors (1.5)": ("create_session", "get_session", "list_sessions", "update_intent", "revoke_session", "_anchor_record", "_to_session"),
    "intent drafts (1.5)": ("create_draft", "get_draft", "resolve_draft", "link_draft_session", "_draft_proposal", "_refresh_draft", "_to_draft"),
    "tools, agents, policies (1.9)": ("register_tool", "is_tool_registered", "get_tool", "list_tools", "_optional_list", "_to_tool", "create_agent", "get_agent",
                                      "revoke_agent", "_to_agent", "create_policy", "list_policies", "policies_for_session", "_to_policy"),
    "pipeline writes and reads (1.7)": ("claim_signed_request", "record_decision", "update_decision_latency", "recent_activity", "recent_calls", "count_blocks"),
    "approvals (1.6)": ("list_pending_approvals", "get_approval", "resolve_approval", "consume_approval", "_refresh_approval", "_to_approval"),
    "audit and monitoring (1.10)": ("audit_for_session", "verify_audit_chain", "pipeline_metrics", "risk_for_session", "findings_for_session"),
}


def fig_store(inv):
    p = Puml(inv, "Data layer — 1.11 Data Store: DatabaseStore and Database", direction="left to right direction")
    p.open(P111, "data layer", DATA)
    p.cls(B + "services/store.py", "DatabaseStore", sections=STORE_SECTIONS, maxlen=96)
    p.cls(B + "db/session.py", "Database")
    p.cls(B + "services/store.py", "VersionConflictError", extends=False)
    p.cls(B + "services/store.py", "SessionNotFoundError", extends=False)
    p.cls(B + "services/store.py", "ReplayError", extends=False)
    p.close()
    p.raw("""
class "ORM models (previous figure)" as ORM <<db/models.py>>
class "PostgreSQL 17 (SQLite in tests)" as PG <<database>>
DatabaseStore o--> Database : database
DatabaseStore ..> ORM : reads / writes records
Database ..> PG : SQLAlchemy engine,\\nsession_factory
DatabaseStore ..> VersionConflictError : «raise» stale anchor (409)
DatabaseStore ..> SessionNotFoundError : «raise»
DatabaseStore ..> ReplayError : «raise» nonce / sequence
""")
    notes(p, P111, """
note bottom of Database
  DatabaseStore is the only class that touches the database.
  Section titles show which Level 1 component each method
  group serves. record_decision() writes the action, decision,
  findings, risk change, approval (on ESCALATE) and audit event,
  and moves the chain head, in one transaction.
  list_sessions(owner) and list_pending_approvals(owner) return
  only that owner's rows; list_policies(owner) returns the global
  policies plus that owner's; consume_approval refuses an expired
  approval.
end note
""")
    p.raw(LEGEND)
    return p


FIGS = {
    "class_sdk_core": fig_sdk_core,
    "class_sdk_contracts": fig_sdk_contracts,
    "class_adapters_gateway": fig_adapters_gateway,
    "class_auth": fig_auth,
    "class_routers": fig_routers,
    "class_intent": fig_intent,
    "class_pipeline": fig_pipeline,
    "class_signals": fig_signals,
    "class_scanner": fig_scanner,
    "class_approval_registry": fig_approval_registry,
    "class_audit": fig_audit,
    "class_orm": fig_orm,
    "class_store": fig_store,
}

if __name__ == "__main__":
    inv = Inventory(sys.argv[1])
    out = Path(sys.argv[2])
    only = sys.argv[3:] or list(FIGS)
    for name in only:
        FIGS[name](inv).save(out / f"{name}.puml")
        print("wrote", name)
