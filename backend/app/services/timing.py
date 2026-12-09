from contextlib import contextmanager
from time import perf_counter


class PipelineTimer:
    def __init__(self) -> None:
        self._started = perf_counter()
        self.timings_ms: dict[str, float] = {}

    @contextmanager
    def stage(self, name: str):
        started = perf_counter()
        try:
            yield
        finally:
            self.timings_ms[name] = round((perf_counter() - started) * 1_000, 6)

    @property
    def elapsed_ms(self) -> float:
        return round((perf_counter() - self._started) * 1_000, 6)


# KPI 6 (ASGP-7): the pipeline's stages grouped into the five layers of the latency breakdown.
# t_audit_db is not a stage: governance times the decision and audit write itself.
LAYER_STAGES: dict[str, tuple[str, ...]] = {
    "t_crypto": ("intent_token", "cryptographic_verification"),
    "t_policy": ("session_validation", "tool_registry", "policy_evaluation", "owner_preapproval"),
    "t_tier1": ("intent_alignment", "injection_analysis", "behavior_analysis", "risk_evaluation"),
    "t_tier2": ("llm_judge",),
}
LAYERS = (*LAYER_STAGES, "t_audit_db")


def layer_timings(stage_timings_ms: dict[str, float], audit_db_ms: float) -> dict[str, float]:
    """The five layer totals in milliseconds; a layer with no stage that ran is 0."""
    layers = {
        layer: round(sum(stage_timings_ms.get(stage, 0.0) for stage in stages), 6)
        for layer, stages in LAYER_STAGES.items()
    }
    layers["t_audit_db"] = round(audit_db_ms, 6)
    return layers


def decision_path(stage_timings_ms: dict[str, float]) -> str:
    """``slow`` when the LLM judge was consulted (even if it failed), otherwise ``fast``."""
    return "slow" if "llm_judge" in stage_timings_ms else "fast"
