from dataclasses import dataclass

from app.db.session import Database
from app.services.ai import AIProvider, IntentAlignmentService, MockProvider
from app.services.behavior import BehavioralAnalyzer
from app.services.crypto import RequestCryptoVerifier
from app.services.governance import GovernanceService
from app.services.injection import InjectionDetector
from app.services.intent import RuleBasedScopeDrafter, ScopeDrafter
from app.services.intent_service import IntentService
from app.services.intent_tokens import IntentTokenService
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


@dataclass(frozen=True)
class PipelineOptions:
    require_intent_token: bool = False
    intent_signing_key: str = ""
    intent_token_ttl_seconds: int = 3600


def build_container(
    database_url: str,
    *,
    initialize_schema: bool = False,
    approval_ttl_seconds: int = 300,
    ai_provider: AIProvider | None = None,
    max_blocks_per_session: int = 5,
    options: PipelineOptions | None = None,
    drafter: ScopeDrafter | None = None,
) -> ServiceContainer:
    options = options or PipelineOptions()
    database = Database(database_url)
    if initialize_schema:
        database.create_schema()
    store = DatabaseStore(database)
    provider = ai_provider or MockProvider()
    if drafter is None:
        drafter = RuleBasedScopeDrafter()
    tokens = IntentTokenService(
        options.intent_signing_key, ttl_seconds=options.intent_token_ttl_seconds
    )
    governance = GovernanceService(
        store,
        PermissionPolicy(),
        RiskEngine(),
        RequestCryptoVerifier(store),
        IntentAlignmentService(provider),
        InjectionDetector(),
        BehavioralAnalyzer(),
        approval_ttl_seconds,
        max_blocks_per_session=max_blocks_per_session,
        intent_tokens=tokens,
        require_intent_token=options.require_intent_token,
    )
    return ServiceContainer(
        database=database,
        store=store,
        governance=governance,
        intents=IntentService(store, drafter, tokens),
        intent_tokens=tokens,
    )
