"""Schema-validated generation with bounded retries, repair prompts and provider fallback.

Flow per stage:
  for each candidate model (max MAX_MODELS_PER_STAGE):
      attempt 1: normal prompt;  attempt 2: repair prompt that quotes the validator error
      provider failure (after gateway retries) -> next candidate (fallback)
      invalid output twice                       -> next candidate (escalation)
  nothing valid -> StructuredFailure (controlled failure; caller must NOT report success)
"""
from dataclasses import dataclass, field

from .. import config
from ..budget import BudgetExceeded
from ..prompts import build_repair_user
from ..schemas import SchemaError, parse_and_validate
from . import gateway
from .providers import ProviderError


class StructuredFailure(Exception):
    def __init__(self, kind: str, message: str, trace: list):
        super().__init__(message)
        self.kind = kind            # provider_unavailable | invalid_output | budget
        self.message = message
        self.trace = trace


@dataclass
class StructuredResult:
    data: dict
    model_id: str
    attempts: int
    trace: list = field(default_factory=list)   # one entry per model call / validation outcome
    fallback_used: bool = False


def generate(ctx, candidates, *, stage: str, task: str, system: str, user: str, schema: dict,
             image_path: str | None = None, params: dict | None = None) -> StructuredResult:
    trace: list = []
    total_attempts = 0
    kinds_seen = set()
    for idx, cand in enumerate(candidates[: config.MAX_MODELS_PER_STAGE + 2]):
        spec = cand.spec
        if idx > 0:
            ctx.event("fallback", stage=stage, to=spec.id)
        models_with_output = len({t["model"] for t in trace if t.get("model_produced_output")})
        if models_with_output >= config.MAX_MODELS_PER_STAGE:
            break
        prompt_user, last_bad, last_err = user, "", ""
        for attempt in range(1, config.MAX_SCHEMA_ATTEMPTS_PER_MODEL + 1):
            total_attempts += 1
            try:
                res = gateway.call(ctx, spec, stage=stage, task=task, system=system, user=prompt_user,
                                   image_path=image_path, params=params)
            except BudgetExceeded:
                raise
            except ProviderError as e:
                trace.append({"model": spec.id, "attempt": attempt, "outcome": f"provider_error:{e.kind}",
                              "detail": str(e)[:160]})
                kinds_seen.add("provider")
                break   # next candidate
            try:
                data = parse_and_validate(res.text, schema)
                trace.append({"model": spec.id, "attempt": attempt, "outcome": "valid", "model_produced_output": True})
                return StructuredResult(data, spec.id, total_attempts, trace, fallback_used=idx > 0)
            except SchemaError as se:
                kinds_seen.add("invalid")
                trace.append({"model": spec.id, "attempt": attempt, "outcome": f"invalid:{se.kind}",
                              "detail": se.message[:200], "model_produced_output": True})
                ctx.event("validation_failed", model=spec.id, stage=stage, error=se.kind, attempt=attempt)
                last_bad, last_err = res.text, se.message
                prompt_user = build_repair_user(user, last_err, last_bad)
    if "invalid" in kinds_seen:
        raise StructuredFailure("invalid_output",
                                f"No valid structured output after {total_attempts} bounded attempts", trace)
    raise StructuredFailure("provider_unavailable", "All candidate providers failed", trace)
