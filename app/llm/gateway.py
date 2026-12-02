"""Backend-controlled LLM gateway.

Responsibilities: parameter control, retries with exponential back-off for transient errors,
circuit breaker per model, budget guard, usage/cost tracking, full call logging, and
(admin-only) fault injection used by the evaluation suite.
"""
import json
import threading
import time
from dataclasses import dataclass

from .. import budget, config, db, tokens
from ..prompts import PROMPT_VERSION
from . import providers
from .providers import (ProviderAuthError, ProviderError, ProviderOutage, ProviderRateLimit, ProviderTimeout)
from .registry import ModelSpec

_FAULT_CLASSES = {"timeout": ProviderTimeout, "rate_limit": ProviderRateLimit, "outage": ProviderOutage,
                  "invalid_credentials": ProviderAuthError}


@dataclass
class LLMResult:
    text: str
    model_id: str
    in_tokens: int
    out_tokens: int
    cost: float
    latency_ms: int
    attempts: int


class CircuitBreaker:
    def __init__(self):
        self._fails: dict[str, int] = {}
        self._open_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def is_open(self, model_id: str) -> bool:
        with self._lock:
            return self._open_until.get(model_id, 0) > time.time()

    def failure(self, model_id: str, hard: bool = False):
        with self._lock:
            self._fails[model_id] = self._fails.get(model_id, 0) + 1
            if hard or self._fails[model_id] >= config.BREAKER_THRESHOLD:
                self._open_until[model_id] = time.time() + config.BREAKER_COOLDOWN_S

    def success(self, model_id: str):
        with self._lock:
            self._fails[model_id] = 0
            self._open_until.pop(model_id, None)

    def snapshot(self) -> dict:
        with self._lock:
            return {m: {"consecutive_failures": n, "open": self._open_until.get(m, 0) > time.time()}
                    for m, n in self._fails.items()}

    def reset(self):
        with self._lock:
            self._fails.clear()
            self._open_until.clear()


breaker = CircuitBreaker()


def _mutate_output(text: str, fault: dict) -> str:
    """Simulate a model returning bad structured output (evaluation task 4 / 3 / 6)."""
    mode = fault["mode"]
    if mode == "malformed_json":
        return text[: max(5, len(text) // 2)]
    try:
        d = json.loads(text)
    except Exception:
        return text
    if mode == "missing_field":
        d.pop("category", None)
    elif mode == "wrong_type":
        d["severity"] = "very high"
    elif mode == "invalid_value":
        d["category"] = "unicorn_infrastructure"
    elif mode == "flip_category":
        cats = config.CATEGORIES
        if d.get("category") in cats:
            d["category"] = cats[(cats.index(d["category"]) + int(fault.get("shift", 1))) % len(cats)]
    elif mode == "hallucinate":
        if not d.get("location"):
            d["location"] = "MG Road, Sector 5"
            d["evidence_quotes"] = ["blocked drain on MG Road, Sector 5"]
        d["reported_date"] = d.get("reported_date") or "12/03/2024"
    return json.dumps(d)


def call(ctx, spec: ModelSpec, *, stage: str, task: str, system: str, user: str,
         image_path: str | None = None, params: dict | None = None) -> LLMResult:
    p = {**spec.params, **(params or {})}
    in_est = tokens.estimate_tokens(system) + tokens.estimate_tokens(user)
    if in_est + p["max_tokens"] > spec.context_tokens:
        raise providers.ProviderBadRequest(
            f"Input (~{in_est} tokens) exceeds {spec.id} context window ({spec.context_tokens}).")

    # budget guard: never start a paid call that would break the budget
    est_cost = spec.cost(in_est, p["max_tokens"] // 2)
    if not spec.free:
        budget.check(ctx.user["id"], est_cost)

    last_err: ProviderError | None = None
    for attempt in range(1, config.MAX_TRANSIENT_RETRIES + 2):
        t0 = time.time()
        try:
            fault = ctx.take_provider_fault(spec.id)
            if fault:
                raise _FAULT_CLASSES[fault](f"[simulated] {fault}")
            raw, in_tok, out_tok = providers.dispatch(spec, task, system, user, p, image_path)
            ofault = ctx.take_output_fault(spec.id, stage)
            if ofault:
                raw = _mutate_output(raw, ofault)
                ctx.event("output_fault_injected", model=spec.id, stage=stage, mode=ofault["mode"])
            in_tok = in_tok or in_est
            out_tok = out_tok or tokens.estimate_tokens(raw)
            cost = spec.cost(in_tok, out_tok)
            latency = int((time.time() - t0) * 1000)
            _log(ctx, spec, stage, task, attempt, "ok", None, in_tok, out_tok, cost, latency, p)
            ctx.add_usage(in_tok, out_tok, cost)
            breaker.success(spec.id)
            return LLMResult(raw, spec.id, in_tok, out_tok, cost, latency, attempt)
        except ProviderError as e:
            last_err = e
            latency = int((time.time() - t0) * 1000)
            _log(ctx, spec, stage, task, attempt, "error", e.kind, 0, 0, 0.0, latency, p)
            ctx.event("provider_error", model=spec.id, stage=stage, error=e.kind, attempt=attempt)
            if isinstance(e, ProviderAuthError):
                breaker.failure(spec.id, hard=True)   # never retry bad credentials
                raise
            if not e.retryable or attempt > config.MAX_TRANSIENT_RETRIES:
                breaker.failure(spec.id)
                raise
            delay = min(e.retry_after or config.BACKOFF_BASE_S * (2 ** (attempt - 1)), 2.0)
            ctx.event("retry_scheduled", model=spec.id, stage=stage, delay_s=round(delay, 2))
            time.sleep(delay)
    raise last_err  # pragma: no cover


def _log(ctx, spec, stage, task, attempt, status, err, in_tok, out_tok, cost, latency, p):
    db.x("INSERT INTO llm_calls(run_id,complaint_id,user_id,stage,task,model_id,vendor,prompt_version,attempt,status,"
         "error_type,input_tokens,output_tokens,cost_usd,latency_ms,temperature,top_p,max_tokens,created_at)"
         " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
         (ctx.run_id, ctx.complaint_id, ctx.user["id"], stage, task, spec.id, spec.vendor, PROMPT_VERSION, attempt,
          status, err, in_tok, out_tok, cost, latency, p["temperature"], p["top_p"], p["max_tokens"], db.now()))
