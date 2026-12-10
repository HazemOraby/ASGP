import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.actions import router as actions_router
from app.api.agents import router as agents_router
from app.api.approvals import router as approvals_router
from app.api.audit import router as audit_router
from app.api.health import router as health_router
from app.api.intents import router as intents_router
from app.api.metrics import prometheus_metrics
from app.api.metrics import router as metrics_router
from app.api.policies import router as policies_router
from app.api.risk import router as risk_router
from app.api.security import router as security_router
from app.api.sessions import router as sessions_router
from app.api.tools import router as tools_router
from app.core.auth import API_KEY_HEADER, AuthConfig, AuthMode
from app.core.browser_sessions import router as browser_auth_router
from app.core.config import get_settings
from app.core.http_hardening import RequestLimitMiddleware, SecurityHeadersMiddleware
from app.core.logging import REQUEST_ID_HEADER, RequestIDMiddleware, configure_logging
from app.core.production import insecure_settings, refusal_message
from app.core.ratelimit import LimiterBackend, RateLimiter, RateLimitMiddleware, RedisRateLimiter
from app.services.ai import AIProvider
from app.services.container import PipelineOptions, build_container
from app.services.injection import InjectionDetector
from app.services.intent import ScopeDrafter
from app.services.judge import Judge
from app.services.metric_counters import RedisMetricCounterStore
from app.services.notify import ApprovalNotifier


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings.log_level, log_format=settings.log_format)
    yield
    services = getattr(application.state, "services", None)
    notifier = getattr(services, "notifier", None)
    try:
        if notifier is not None:
            notifier.close()  # finish queued events before flushing their counters
    finally:
        store = getattr(services, "store", None)
        if store is not None:
            await anyio.to_thread.run_sync(store.close)


def create_app(
    *,
    database_url: str | None = None,
    initialize_schema: bool = False,
    approval_ttl_seconds: int = 300,
    preapproval_ttl_seconds: int | None = None,
    ai_provider: AIProvider | None = None,
    auth_mode: AuthMode | None = None,
    api_keys: str | None = None,
    max_blocks_per_session: int | None = None,
    pipeline: PipelineOptions | None = None,
    judge: Judge | None = None,
    injection: InjectionDetector | None = None,
    drafter: ScopeDrafter | None = None,
    notifier: ApprovalNotifier | None = None,
    rate_limit_enabled: bool | None = None,
    rate_limit_verify_requests: int | None = None,
    rate_limit_auth_requests: int | None = None,
    rate_limit_window_seconds: int | None = None,
    rate_limiter: LimiterBackend | None = None,
    hsts_enabled: bool | None = None,
    max_request_body_bytes: int | None = None,
    request_timeout_seconds: float | None = None,
) -> FastAPI:
    settings = get_settings()
    metric_counter_store = (
        RedisMetricCounterStore(settings.rate_limit_redis_url)
        if settings.rate_limit_backend == "redis"
        else None
    )
    hsts = settings.environment == "production" if hsts_enabled is None else hsts_enabled
    body_limit = (
        settings.max_request_body_bytes
        if max_request_body_bytes is None
        else max_request_body_bytes
    )
    req_timeout = (
        settings.request_timeout_seconds
        if request_timeout_seconds is None
        else request_timeout_seconds
    )
    auth = AuthConfig.from_spec(
        auth_mode or settings.auth_mode,
        settings.api_keys if api_keys is None else api_keys,
    )
    if auth.mode == "disabled" and settings.environment == "production":
        raise RuntimeError("Authentication cannot be disabled in production")
    if auth.mode == "disabled":
        logging.getLogger(__name__).warning(
            "ASGP authentication is DISABLED: every caller is treated as admin. "
            "Use only for local tests and in-process evaluation."
        )
    elif auth.key_count == 0:
        logging.getLogger(__name__).warning(
            "ASGP_API_KEYS is empty: every protected endpoint will return 401."
        )
    rl_enabled = settings.rate_limit_enabled if rate_limit_enabled is None else rate_limit_enabled
    if settings.environment != "test":
        problems = insecure_settings(
            api_keys=None
            if auth.mode == "disabled"
            else (settings.api_keys if api_keys is None else api_keys),
            intent_signing_key=settings.intent_signing_key,
            database_url=database_url or settings.database_url,
            allowed_origins=settings.allowed_origins,
            approval_webhook_url=settings.approval_webhook_url,
            approval_webhook_secret=settings.approval_webhook_secret,
            injection_classifier=settings.injection_classifier,
            workers=settings.workers,
            rate_limit_enabled=rl_enabled,
            rate_limit_backend=(
                "custom" if rate_limiter is not None else settings.rate_limit_backend
            ),
        )
        if problems and settings.environment == "production":
            raise RuntimeError(refusal_message(problems))
        for problem in problems:
            logging.getLogger(__name__).warning("Insecure setting (development only): %s", problem)
        if settings.workers > 1 and not settings.intent_signing_key:
            # Each worker would make its own ephemeral key, so a token issued by one worker
            # would fail on the others. Refuse in every environment, not only production.
            raise RuntimeError(
                "ASGP_WORKERS > 1 needs ASGP_INTENT_SIGNING_KEY: without it each worker signs "
                "intent tokens with its own ephemeral key."
            )
    docs = settings.docs_enabled
    application = FastAPI(
        title="ASGP API",
        version="0.1.0",
        description="Security governance gateway for integrated AI-agent tool calls.",
        lifespan=lifespan,
        docs_url="/docs" if docs else None,
        redoc_url="/redoc" if docs else None,
        openapi_url="/openapi.json" if docs else None,
    )
    application.state.environment = settings.environment
    application.state.services = build_container(
        database_url or settings.database_url,
        initialize_schema=initialize_schema,
        approval_ttl_seconds=approval_ttl_seconds,
        preapproval_ttl_seconds=(
            settings.preapproval_ttl_seconds
            if preapproval_ttl_seconds is None
            else preapproval_ttl_seconds
        ),
        ai_provider=ai_provider,
        max_blocks_per_session=max_blocks_per_session or settings.max_blocks_per_session,
        options=pipeline
        or PipelineOptions(
            alignment_provider=settings.alignment_provider,
            embedding_model=settings.embedding_model,
            alignment_calibration=settings.alignment_calibration,
            injection_classifier=settings.injection_classifier,
            injection_model_dir=settings.injection_model_dir,
            injection_timeout_seconds=settings.injection_timeout_seconds,
            judge=settings.judge,
            ollama_url=settings.ollama_url,
            judge_model=settings.judge_model,
            judge_timeout_seconds=settings.judge_timeout_seconds,
            judge_recheck_seconds=settings.judge_recheck_seconds,
            require_intent_token=settings.require_intent_token,
            intent_signing_key=settings.intent_signing_key,
            intent_previous_signing_keys=settings.intent_previous_signing_keys,
            intent_token_ttl_seconds=settings.intent_token_ttl_seconds,
            checkpoint_public_key=settings.checkpoint_public_key,
            approval_webhook_url=settings.approval_webhook_url,
            approval_webhook_secret=settings.approval_webhook_secret,
            approval_webhook_timeout_seconds=settings.approval_webhook_timeout_seconds,
        ),
        judge=judge,
        injection=injection,
        drafter=drafter,
        notifier=notifier,
        metric_counter_store=metric_counter_store,
    )
    application.state.auth = auth
    rl_verify_limit = (
        settings.rate_limit_verify_requests
        if rate_limit_verify_requests is None
        else rate_limit_verify_requests
    )
    rl_auth_limit = (
        settings.rate_limit_auth_requests
        if rate_limit_auth_requests is None
        else rate_limit_auth_requests
    )
    rl_window = (
        settings.rate_limit_window_seconds
        if rate_limit_window_seconds is None
        else rate_limit_window_seconds
    )
    limiter = rate_limiter or (
        RedisRateLimiter(
            settings.rate_limit_redis_url,
            counter_store=application.state.services.store,
        )
        if rl_enabled and settings.rate_limit_backend == "redis"
        else RateLimiter(counter_store=application.state.services.store)
    )
    application.state.rate_limiter = limiter

    if rl_enabled:
        application.add_middleware(
            RateLimitMiddleware,
            limiter=limiter,
            api_prefix=settings.api_prefix,
            verify_limit=rl_verify_limit,
            auth_limit=rl_auth_limit,
            window_seconds=rl_window,
            authenticator=lambda key: auth.authenticate(key) is not None,
        )

    application.add_middleware(
        RequestLimitMiddleware,
        max_body_bytes=body_limit,
        timeout_seconds=req_timeout,
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.allowed_origins),
        allow_credentials=True,
        allow_methods=["DELETE", "GET", "POST", "PUT"],
        allow_headers=[
            "Content-Type",
            "X-ASGP-Browser",
            "Authorization",
            API_KEY_HEADER,
            REQUEST_ID_HEADER,
        ],
        expose_headers=[REQUEST_ID_HEADER],
    )
    application.add_middleware(
        SecurityHeadersMiddleware,
        hsts_enabled=hsts,
    )
    # Outermost, so every answer (413, 504 and 429 included) carries X-Request-ID.
    application.add_middleware(RequestIDMiddleware)
    application.include_router(browser_auth_router, prefix=settings.api_prefix)
    application.include_router(health_router, prefix=settings.api_prefix)
    application.include_router(sessions_router, prefix=settings.api_prefix)
    application.include_router(intents_router, prefix=settings.api_prefix)
    application.include_router(tools_router, prefix=settings.api_prefix)
    application.include_router(actions_router, prefix=settings.api_prefix)
    application.include_router(agents_router, prefix=settings.api_prefix)
    application.include_router(audit_router, prefix=settings.api_prefix)
    application.include_router(policies_router, prefix=settings.api_prefix)
    application.include_router(approvals_router, prefix=settings.api_prefix)
    application.include_router(risk_router, prefix=settings.api_prefix)
    application.include_router(security_router, prefix=settings.api_prefix)
    application.include_router(metrics_router, prefix=settings.api_prefix)
    application.add_api_route("/metrics", prometheus_metrics, methods=["GET"], tags=["metrics"])
    return application


app = create_app()
