from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import PlainTextResponse

from app.api.dependencies import get_container
from app.core.auth import AdminOnly, HumanUser
from app.services.container import ServiceContainer
from app.services.judge import AutoOllamaJudge, Judge
from app.services.notify import notifier_metric_lines

router = APIRouter(prefix="/metrics", tags=["metrics"])
Services = Annotated[ServiceContainer, Depends(get_container)]

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def format_prometheus_metrics(
    snapshot: dict[str, Any],
    rate_limit_rejections: dict[str, int],
    judge: Judge | None = None,
    webhook_lines: list[str] | None = None,
) -> str:
    lines: list[str] = [
        "# HELP asgp_decisions_total Total verification decisions by outcome.",
        "# TYPE asgp_decisions_total counter",
    ]
    decisions: dict[str, int] = snapshot["decisions_by_outcome"]
    for outcome, count in sorted(decisions.items()):
        lines.append(f'asgp_decisions_total{{outcome="{outcome}"}} {count}')

    lines.extend(
        [
            "# HELP asgp_pipeline_latency_seconds Verification pipeline latency in seconds.",
            "# TYPE asgp_pipeline_latency_seconds histogram",
        ]
    )
    buckets: dict[float, int] = snapshot["latency_buckets"]
    for bound in sorted(buckets):
        lines.append(f'asgp_pipeline_latency_seconds_bucket{{le="{bound}"}} {buckets[bound]}')
    latency_count = int(snapshot["latency_count"])
    latency_sum = float(snapshot["latency_sum_seconds"])
    lines.append(f'asgp_pipeline_latency_seconds_bucket{{le="+Inf"}} {latency_count}')
    lines.append(f"asgp_pipeline_latency_seconds_sum {latency_sum:.6f}")
    lines.append(f"asgp_pipeline_latency_seconds_count {latency_count}")

    lines.extend(
        [
            "# HELP asgp_approvals_pending Current number of pending approvals.",
            "# TYPE asgp_approvals_pending gauge",
            f"asgp_approvals_pending {snapshot['pending_approvals']}",
            "# HELP asgp_approvals_expired Current number of expired approvals.",
            "# TYPE asgp_approvals_expired gauge",
            f"asgp_approvals_expired {snapshot['expired_approvals']}",
            "# HELP asgp_rate_limit_rejections_total Total HTTP 429 rate-limit rejections.",
            "# TYPE asgp_rate_limit_rejections_total counter",
        ]
    )
    for bucket, count in sorted(rate_limit_rejections.items()):
        lines.append(f'asgp_rate_limit_rejections_total{{bucket="{bucket}"}} {count}')

    lines.extend(
        [
            "# HELP asgp_audit_check_failures_total Total failed audit chain verification checks.",
            "# TYPE asgp_audit_check_failures_total counter",
            f"asgp_audit_check_failures_total {snapshot['audit_check_failures']}",
        ]
    )
    lines.extend(judge_metric_lines(judge))
    lines.extend(webhook_lines or [])
    return "\n".join(lines) + "\n"


JUDGE_STATES = ("none", "on", "model_missing", "off")


def judge_metric_lines(judge: Judge | None) -> list[str]:
    """The judge's current state, as last seen; reading /metrics never probes Ollama (ASGP-78)."""
    if judge is None:
        current, changes = "none", 0
    elif isinstance(judge, AutoOllamaJudge):
        current, changes = judge.state, judge.state_changes
    else:
        current, changes = "on", 0
    lines = [
        "# HELP asgp_judge_state Local LLM judge state (1 for the current state): none = not "
        "configured, on, model_missing = Ollama answers without the model, off = unreachable.",
        "# TYPE asgp_judge_state gauge",
    ]
    lines.extend(
        f'asgp_judge_state{{state="{state}"}} {1 if state == current else 0}'
        for state in JUDGE_STATES
    )
    lines.extend(
        [
            "# HELP asgp_judge_state_changes_total Judge state changes seen since start-up "
            "(ASGP_JUDGE=auto).",
            "# TYPE asgp_judge_state_changes_total counter",
            f"asgp_judge_state_changes_total {changes}",
        ]
    )
    return lines


@router.get("", response_class=PlainTextResponse)
async def prometheus_metrics(
    request: Request,
    services: Services,
    _: AdminOnly,
) -> PlainTextResponse:
    snapshot = services.store.prometheus_metrics_snapshot()
    limiter = getattr(request.app.state, "rate_limiter", None)
    rejections = (
        limiter.rejection_counts() if limiter is not None else {"verify": 0, "auth_fail": 0}
    )
    body = format_prometheus_metrics(
        snapshot,
        rejections,
        services.governance.judge,
        notifier_metric_lines(services.notifier),
    )
    return PlainTextResponse(content=body, media_type=PROMETHEUS_CONTENT_TYPE)


@router.get("/pipeline")
async def pipeline_metrics(services: Services, _: HumanUser) -> dict[str, object]:
    return services.store.pipeline_metrics()
