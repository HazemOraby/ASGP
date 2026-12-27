from dataclasses import dataclass

from app.core.audit_export import load_public_key
from app.core.metric_counters import MetricCounterStore
from app.db.session import Database
from app.services.ai import AIProvider, IntentAlignmentService
from app.services.behavior import BehavioralAnalyzer
from app.services.classifier import build_classifier
from app.services.crypto import RequestCryptoVerifier
from app.services.embeddings import build_alignment_provider
from app.services.governance import GovernanceService
from app.services.injection import InjectionDetector
from app.services.intent import RuleBasedScopeDrafter, ScopeDrafter
from app.services.intent_service import IntentService
from app.services.intent_tokens import IntentTokenService
from app.services.judge import Judge, OllamaJudge, OllamaScopeDrafter, build_judge
from app.services.notify import ApprovalNotifier
from app.services.policy import PermissionPolicy
from app.services.risk import RiskEngine
from app.services.store import DatabaseStore


@dataclass(frozen=True)
class ServiceContainer:
    database: Database
    store: DatabaseStore
    governance: GovernanceService
    intents: IntentService
    intent_tokens: IntentTokenService
    preapproval_ttl_seconds: int
    injection: InjectionDetector
    notifier: ApprovalNotifier | None = None


@dataclass(frozen=True)
class PipelineOptions:
    alignment_provider: str = "lexical"
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    alignment_calibration: str = ""
    injection_classifier: str = "none"
    injection_model_dir: str = ""
    injection_timeout_seconds: float = 4.0
    judge: str = "none"
    ollama_url: str = "http://127.0.0.1:11434"
    judge_model: str = "qwen2.5:3b"
    judge_timeout_seconds: float = 10.0
    judge_recheck_seconds: float = 60.0
    require_intent_token: bool = False
    intent_signing_key: str = ""
    intent_previous_signing_keys: str = ""
    intent_token_ttl_seconds: int = 3600
    checkpoint_public_key: str = ""
    approval_webhook_url: str = ""
    approval_webhook_secret: str = ""
    approval_webhook_timeout_seconds: float = 3.0


def build_container(
    database_url: str,
    *,
    initialize_schema: bool = False,
    approval_ttl_seconds: int = 300,
    preapproval_ttl_seconds: int = 24 * 3600,
    ai_provider: AIProvider | None = None,
    max_blocks_per_session: int = 5,
    options: PipelineOptions | None = None,
    judge: Judge | None = None,
    injection: InjectionDetector | None = None,
    drafter: ScopeDrafter | None = None,
    notifier: ApprovalNotifier | None = None,
    metric_counter_store: MetricCounterStore | None = None,
) -> ServiceContainer:
    options = options or PipelineOptions()
    database = Database(database_url)
    if initialize_schema:
        database.create_schema()
    store = DatabaseStore(
        database,
        shared_metric_counter_store=metric_counter_store,
        audit_prune_public_key=(
            load_public_key(options.checkpoint_public_key)
            if options.checkpoint_public_key
            else None
        ),
    )
    provider = ai_provider or build_alignment_provider(
        options.alignment_provider,
        model=options.embedding_model,
        calibration=options.alignment_calibration,
    )
    # Built before anything else that could be slow: a bad model stops the start-up here.
    if injection is None:
        injection = InjectionDetector(
            build_classifier(
                options.injection_classifier,
                model_dir=options.injection_model_dir,
                time_limit=options.injection_timeout_seconds,
            ),
            timeout_seconds=options.injection_timeout_seconds,
        )
    if judge is None:
        judge = build_judge(
            options.judge,
            base_url=options.ollama_url,
            model=options.judge_model,
            timeout_seconds=options.judge_timeout_seconds,
            recheck_seconds=options.judge_recheck_seconds,
        )
    if drafter is None:
        drafter = RuleBasedScopeDrafter()
        if isinstance(judge, OllamaJudge):
            drafter = OllamaScopeDrafter(judge, fallback=drafter)
    tokens = IntentTokenService(
        options.intent_signing_key,
        ttl_seconds=options.intent_token_ttl_seconds,
        previous_signing_keys=options.intent_previous_signing_keys,
    )
    if notifier is None and options.approval_webhook_url:
        notifier = ApprovalNotifier(
            options.approval_webhook_url,
            options.approval_webhook_secret,
            timeout_seconds=options.approval_webhook_timeout_seconds,
            counter_store=store,
        )
    elif notifier is not None and getattr(notifier, "counter_store", None) is None:
        notifier.counter_store = store
    governance = GovernanceService(
        store,
        PermissionPolicy(),
        RiskEngine(),
        RequestCryptoVerifier(store),
        IntentAlignmentService(provider),
        injection,
        BehavioralAnalyzer(),
        approval_ttl_seconds,
        max_blocks_per_session=max_blocks_per_session,
        intent_tokens=tokens,
        require_intent_token=options.require_intent_token,
        judge=judge,
        notifier=notifier,
    )
    return ServiceContainer(
        database=database,
        store=store,
        governance=governance,
        intents=IntentService(store, drafter, tokens),
        intent_tokens=tokens,
        preapproval_ttl_seconds=preapproval_ttl_seconds,
        injection=injection,
        notifier=notifier,
    )
