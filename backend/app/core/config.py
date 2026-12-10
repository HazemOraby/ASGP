import os
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

AlignmentProviderName = Literal["lexical", "hashing", "sentence-transformers"]
JudgeName = Literal["none", "ollama", "auto"]
InjectionClassifierName = Literal["none", "mock", "onnx"]


DEFAULT_MAX_WORKERS = 4


def default_workers(cpu_count: int | None = None) -> int:
    """Default worker count when ``ASGP_WORKERS`` is unset in production.

    Bounded at ``DEFAULT_MAX_WORKERS`` so the workers' SQLAlchemy connection pools stay well
    below PostgreSQL's default ``max_connections`` (100).
    """
    cpus = os.cpu_count() if cpu_count is None else cpu_count
    return max(2, min(cpus or 2, DEFAULT_MAX_WORKERS))


def resolve_workers(
    raw: str | None = None,
    *,
    environment: str | None = None,
    cpu_count: int | None = None,
) -> int:
    """Resolve ``ASGP_WORKERS``: explicit positive int, or CPU-based default in production."""
    value = (os.getenv("ASGP_WORKERS", "") if raw is None else raw).strip()
    if value:
        try:
            workers = int(value)
        except ValueError as error:
            raise ValueError("ASGP_WORKERS must be an integer between 1 and 64") from error
        if not 1 <= workers <= 64:
            raise ValueError("ASGP_WORKERS must be an integer between 1 and 64")
        return workers
    env_name = (
        (environment or os.getenv("ASGP_ENVIRONMENT") or os.getenv("ASGP_ENV") or "development")
        .strip()
        .lower()
    )
    return default_workers(cpu_count) if env_name == "production" else 1


class Settings(BaseModel):
    environment: Literal["development", "test", "production"] = "development"
    workers: int = Field(default=1, ge=1, le=64)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["text", "json"] = "text"
    api_prefix: str = Field(default="/api/v1", pattern=r"^/[a-zA-Z0-9/_-]+$")
    database_url: str = "postgresql+psycopg://asgp:change-me@127.0.0.1:5432/asgp"
    allowed_origins: tuple[str, ...] = (
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
    )
    # Authentication (Phase 1.1)
    auth_mode: Literal["required", "disabled"] = "required"
    api_keys: str = ""
    # Risk / run termination (Phase 1.3)
    max_blocks_per_session: int = Field(default=5, ge=1, le=1000)
    # Hybrid pipeline (Phase 2)
    alignment_provider: AlignmentProviderName = "lexical"
    embedding_model: str = "sentence-transformers/all-MiniLM-L6-v2"
    # ASGP-7: low/high cosine calibration from ai/scripts/calibrate_alignment.py (optional).
    alignment_calibration: str = ""
    # ASGP-6: none keeps the regex detector alone; onnx needs ASGP_INJECTION_MODEL_DIR.
    injection_classifier: InjectionClassifierName = "none"
    injection_model_dir: str = ""
    injection_timeout_seconds: float = Field(default=2.0, gt=0, le=30)
    judge: JudgeName = "none"
    ollama_url: str = "http://127.0.0.1:11434"
    judge_model: str = "qwen2.5:3b"
    judge_timeout_seconds: float = Field(default=10.0, gt=0, le=120)
    judge_recheck_seconds: float = Field(default=60.0, ge=5, le=3600)
    require_intent_token: bool = False
    intent_signing_key: str = ""
    intent_previous_signing_keys: str = ""
    intent_token_ttl_seconds: int = Field(default=3600, ge=60, le=7 * 24 * 3600)
    # Public key of the audit checkpoint key: checks retention records (ASGP-86). Empty = a
    # session whose oldest events were removed reports that it can't be checked.
    checkpoint_public_key: str = ""
    # Maximum lifetime of a user's standing pre-approval.
    preapproval_ttl_seconds: int = Field(default=24 * 3600, ge=60, le=30 * 24 * 3600)
    # API rate limiting (ASGP-11)
    rate_limit_enabled: bool = True
    rate_limit_verify_requests: int = Field(default=120, ge=1, le=100_000)
    rate_limit_auth_requests: int = Field(default=30, ge=1, le=100_000)
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    rate_limit_backend: Literal["memory", "redis"] = "memory"
    rate_limit_redis_url: str = "redis://127.0.0.1:6379/0"
    # Interactive API docs (/docs, /redoc, /openapi.json): off in production unless set (ASGP-62)
    expose_docs: bool = False
    # HTTP hardening (ASGP-64)
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024, le=100 * 1024 * 1024)
    request_timeout_seconds: float = Field(default=30.0, gt=0, le=300)
    # Where to POST a signed event when an approval is waiting (ASGP-87); empty = off.
    approval_webhook_url: str = ""
    approval_webhook_secret: str = ""
    approval_webhook_timeout_seconds: float = Field(default=3.0, gt=0, le=30)

    @property
    def docs_enabled(self) -> bool:
        return self.environment != "production" or self.expose_docs

    @field_validator("api_prefix")
    @classmethod
    def normalize_api_prefix(cls, value: str) -> str:
        return value.rstrip("/")

    @model_validator(mode="after")
    def production_requires_auth(self) -> "Settings":
        if self.environment == "production" and self.auth_mode == "disabled":
            raise ValueError("ASGP_AUTH_MODE=disabled is not allowed in production")
        if self.environment == "production" and not self.require_intent_token:
            raise ValueError("ASGP_REQUIRE_INTENT_TOKEN=false is not allowed in production")
        if self.approval_webhook_url:
            from app.services.notify import webhook_url_problem

            problem = webhook_url_problem(self.approval_webhook_url)
            if problem:
                raise ValueError(problem)
            if not self.approval_webhook_secret:
                raise ValueError("ASGP_APPROVAL_WEBHOOK_SECRET is required with a webhook URL")
        return self

    @classmethod
    def from_environment(cls) -> "Settings":
        env = os.getenv
        environment = (env("ASGP_ENVIRONMENT") or env("ASGP_ENV") or "development").strip().lower()
        workers = resolve_workers(env("ASGP_WORKERS"), environment=environment)
        rate_limit_raw = env("ASGP_RATE_LIMIT_ENABLED", "").strip().lower()
        rate_limit_enabled = (
            rate_limit_raw in {"1", "true", "yes"} if rate_limit_raw else environment != "test"
        )
        return cls(
            environment=environment,
            workers=workers,
            log_level=env("ASGP_LOG_LEVEL", "INFO").upper(),
            log_format=env("ASGP_LOG_FORMAT", "text").strip().lower(),
            api_prefix=env("ASGP_API_PREFIX", "/api/v1"),
            database_url=env(
                "ASGP_DATABASE_URL",
                "postgresql+psycopg://asgp:change-me@127.0.0.1:5432/asgp",
            ),
            allowed_origins=tuple(
                origin.strip()
                for origin in env(
                    "ASGP_ALLOWED_ORIGINS",
                    "http://localhost:5173,http://127.0.0.1:5173,"
                    "http://localhost:4173,http://127.0.0.1:4173",
                ).split(",")
                if origin.strip()
            ),
            auth_mode=env("ASGP_AUTH_MODE", "required").lower(),
            api_keys=env("ASGP_API_KEYS", ""),
            max_blocks_per_session=int(env("ASGP_MAX_BLOCKS_PER_SESSION", "5")),
            alignment_provider=env("ASGP_ALIGNMENT_PROVIDER", "lexical").lower(),
            embedding_model=env("ASGP_EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2"),
            alignment_calibration=env("ASGP_ALIGNMENT_CALIBRATION", ""),
            injection_classifier=env("ASGP_INJECTION_CLASSIFIER", "none").strip().lower(),
            injection_model_dir=env("ASGP_INJECTION_MODEL_DIR", "").strip(),
            injection_timeout_seconds=float(env("ASGP_INJECTION_TIMEOUT_SECONDS", "2")),
            judge=env("ASGP_JUDGE", "none").lower(),
            ollama_url=env("ASGP_OLLAMA_URL", "http://127.0.0.1:11434"),
            judge_model=env("ASGP_JUDGE_MODEL", "qwen2.5:3b"),
            judge_timeout_seconds=float(env("ASGP_JUDGE_TIMEOUT_SECONDS", "10")),
            judge_recheck_seconds=float(env("ASGP_JUDGE_RECHECK_SECONDS", "60")),
            # Every call carries a human-confirmed intent token in production (on by default).
            require_intent_token=env(
                "ASGP_REQUIRE_INTENT_TOKEN", "true" if environment == "production" else "false"
            ).lower()
            in {"1", "true", "yes"},
            intent_signing_key=env("ASGP_INTENT_SIGNING_KEY", ""),
            intent_previous_signing_keys=env("ASGP_INTENT_PREVIOUS_SIGNING_KEYS", ""),
            intent_token_ttl_seconds=int(env("ASGP_INTENT_TOKEN_TTL_SECONDS", "3600")),
            checkpoint_public_key=env("ASGP_CHECKPOINT_PUBLIC_KEY", "").strip(),
            preapproval_ttl_seconds=int(env("ASGP_PREAPPROVAL_TTL_SECONDS", "86400")),
            rate_limit_enabled=rate_limit_enabled,
            rate_limit_verify_requests=int(env("ASGP_RATE_LIMIT_VERIFY_REQUESTS", "120")),
            rate_limit_auth_requests=int(env("ASGP_RATE_LIMIT_AUTH_REQUESTS", "30")),
            rate_limit_window_seconds=int(env("ASGP_RATE_LIMIT_WINDOW_SECONDS", "60")),
            rate_limit_backend=env("ASGP_RATE_LIMIT_BACKEND", "memory").lower(),
            rate_limit_redis_url=env("ASGP_RATE_LIMIT_REDIS_URL", "redis://127.0.0.1:6379/0"),
            expose_docs=env("ASGP_EXPOSE_DOCS", "false").lower() in {"1", "true", "yes"},
            max_request_body_bytes=int(env("ASGP_MAX_REQUEST_BODY_BYTES", "1048576")),
            request_timeout_seconds=float(env("ASGP_REQUEST_TIMEOUT_SECONDS", "30")),
            approval_webhook_url=env("ASGP_APPROVAL_WEBHOOK_URL", "").strip(),
            approval_webhook_secret=env("ASGP_APPROVAL_WEBHOOK_SECRET", ""),
            approval_webhook_timeout_seconds=float(
                env("ASGP_APPROVAL_WEBHOOK_TIMEOUT_SECONDS", "3")
            ),
        )


@lru_cache
def get_settings() -> Settings:
    return Settings.from_environment()
