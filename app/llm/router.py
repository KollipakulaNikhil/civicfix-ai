"""Model-selection rules: task complexity, quality, latency, context window and cost.

score = w_q * quality/5  -  w_c * cost_norm  -  w_l * latency_norm  (+ small open-weight bonus for cheap tasks)
Hard filters: provider healthy (circuit breaker), context fits, vision if needed, min quality for the task,
free-only when the budget is nearly exhausted.  Output is a RANKED list = the fallback chain.
"""
from dataclasses import dataclass

from .. import config
from . import gateway
from .registry import ModelSpec, all_models

# task -> (min_quality, w_quality, w_cost, w_latency, complexity)
TASK_PROFILE = {
    "summarize_chunk": (2, 0.4, 2.5, 1.0, "low"),
    "describe_image":  (3, 1.0, 0.8, 0.3, "medium"),
    "extract":         (3, 1.2, 1.2, 0.5, "medium"),
    "verify":          (3, 1.6, 0.6, 0.4, "medium"),
    "tiebreak":        (4, 1.5, 0.4, 0.2, "high"),
}
EXPECTED_OUT = {"summarize_chunk": 200, "describe_image": 120, "extract": 250, "verify": 100, "tiebreak": 100}
MAX_COST_REF = 0.01   # USD, normaliser
MAX_LAT_REF = 3000.0


@dataclass
class Candidate:
    spec: ModelSpec
    score: float
    reason: str


def select(task: str, est_in_tokens: int, *, exclude_ids=(), prefer_other_vendor_than: str | None = None,
           need_vision=False, free_only=False, forced: str | None = None, disabled=()) -> list[Candidate]:
    min_q, wq, wc, wl, complexity = TASK_PROFILE[task]
    cands: list[Candidate] = []
    for m in all_models():
        if m.id in exclude_ids or m.id in disabled:
            continue
        if gateway.breaker.is_open(m.id):
            continue
        out_tokens = m.params["max_tokens"]
        if est_in_tokens + out_tokens > m.context_tokens:
            continue
        if need_vision and not m.vision:
            continue
        if free_only and not m.free:
            continue
        cost = m.cost(est_in_tokens, EXPECTED_OUT[task])
        score = wq * m.quality / 5 - wc * min(cost / MAX_COST_REF, 1.5) - wl * min(m.latency_ms / MAX_LAT_REF, 1.5)
        if complexity == "low" and m.open_weight:
            score += 0.3
        if prefer_other_vendor_than and m.vendor != prefer_other_vendor_than:
            score += 0.6   # independence for verification
        if m.quality < min_q:
            score -= 2.0   # allowed only as a last resort
        reason = (f"{task}[{complexity}] q={m.quality} est_cost=${cost:.5f} latency~{m.latency_ms}ms "
                  f"ctx={m.context_tokens} score={score:.2f}")
        cands.append(Candidate(m, round(score, 3), reason))
    cands.sort(key=lambda c: -c.score)
    if forced:
        cands.sort(key=lambda c: c.spec.id != forced)   # forced model first, rest remain as fallbacks
    return cands
