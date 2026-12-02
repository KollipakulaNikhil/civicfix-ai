"""Model registry: capabilities, context windows, prices and default sampling parameters.

Prices are USD per 1M tokens and are *configurable estimates* used for budgeting - verify against
your provider's current price list before relying on them for billing.
"""
from dataclasses import dataclass, field

from .. import config


@dataclass(frozen=True)
class ModelSpec:
    id: str
    vendor: str            # independence key: verification prefers a different vendor
    backend: str           # gemini | groq | ollama | sim
    model_name: str
    tier: str              # fast | balanced | strong
    quality: int           # 1-5 relative quality for triage tasks
    latency_ms: int        # typical latency estimate
    context_tokens: int
    in_per_m: float
    out_per_m: float
    open_weight: bool = False
    vision: bool = False
    params: dict = field(default_factory=lambda: {"temperature": 0.1, "top_p": 0.9, "max_tokens": 700})

    @property
    def free(self) -> bool:
        return self.in_per_m == 0 and self.out_per_m == 0

    def cost(self, in_tok: int, out_tok: int) -> float:
        return round(in_tok * self.in_per_m / 1e6 + out_tok * self.out_per_m / 1e6, 6)


def _live_models() -> list[ModelSpec]:
    ms = []
    # Free-tier models: price 0 (rate-limited instead of billed). Gemini and Groq are different vendors,
    # so verification can use an independent second opinion.
    if config.GEMINI_API_KEY:
        ms.append(ModelSpec("gemini-flash", "google", "gemini", config.GEMINI_FLASH_MODEL, "strong", 5, 1200,
                            1_000_000, 0.0, 0.0, vision=True))
        ms.append(ModelSpec("gemini-lite", "google", "gemini", config.GEMINI_LITE_MODEL, "fast", 4, 700,
                            1_000_000, 0.0, 0.0, vision=True))
    if config.GROQ_API_KEY:
        ms.append(ModelSpec("groq-llama-70b", "groq", "groq", config.GROQ_LARGE_MODEL, "balanced", 4, 500,
                            128_000, 0.0, 0.0, open_weight=True))
        ms.append(ModelSpec("groq-llama-8b", "groq", "groq", config.GROQ_SMALL_MODEL, "fast", 3, 250,
                            128_000, 0.0, 0.0, open_weight=True))
    if config.OLLAMA_URL:
        ms.append(ModelSpec("llama-local", "ollama", "ollama", config.OLLAMA_MODEL, "fast", 3, 2500, 8_000,
                            0.0, 0.0, open_weight=True))
    return ms


def _sim_models() -> list[ModelSpec]:
    # Offline stand-ins that mimic three vendors / tiers (rule-based; see llm/sim_engine.py).
    return [
        ModelSpec("sim-strong", "sim-google", "sim", "sim-strong-1", "strong", 5, 600, 100_000, 3.0, 15.0, vision=True),
        ModelSpec("sim-balanced", "sim-groq", "sim", "sim-balanced-1", "balanced", 4, 300, 64_000, 0.25, 1.25, vision=True),
        ModelSpec("sim-local", "sim-ollama", "sim", "sim-local-8b", "fast", 3, 150, 2_048, 0.0, 0.0, open_weight=True,
                  params={"temperature": 0.1, "top_p": 0.9, "max_tokens": 400}),
    ]


def all_models() -> list[ModelSpec]:
    return _sim_models() if config.MODE == "sim" else _live_models()


def get(model_id: str) -> ModelSpec:
    for m in all_models():
        if m.id == model_id:
            return m
    raise KeyError(model_id)
