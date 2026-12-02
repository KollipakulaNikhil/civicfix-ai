"""Thin HTTP adapters for each provider (httpx, no vendor SDKs). API keys stay server-side.

Every adapter maps failures to a small, uniform exception hierarchy so the gateway can decide
whether to retry, fall back, or fail.
"""
import base64

import httpx

from .. import config
from . import sim_engine
from .registry import ModelSpec


class ProviderError(Exception):
    retryable = False
    kind = "provider_error"

    def __init__(self, message: str = "", retry_after: float | None = None):
        super().__init__(message or self.kind)
        self.retry_after = retry_after


class ProviderTimeout(ProviderError):
    retryable, kind = True, "timeout"


class ProviderRateLimit(ProviderError):
    retryable, kind = True, "rate_limit"


class ProviderOutage(ProviderError):
    retryable, kind = True, "outage"


class ProviderAuthError(ProviderError):
    retryable, kind = False, "invalid_credentials"


class ProviderBadRequest(ProviderError):
    retryable, kind = False, "bad_request"


def _raise_for(resp: httpx.Response):
    code = resp.status_code
    if code < 400:
        return
    detail = resp.text[:200]
    if code in (401, 403):
        raise ProviderAuthError(detail)
    if code == 429:
        ra = resp.headers.get("retry-after")
        raise ProviderRateLimit(detail, float(ra) if ra and ra.replace(".", "").isdigit() else None)
    if code >= 500 or code == 529:
        raise ProviderOutage(detail)
    raise ProviderBadRequest(detail)


def _post(url: str, headers: dict, body: dict) -> dict:
    try:
        r = httpx.post(url, headers=headers, json=body, timeout=config.REQUEST_TIMEOUT_S)
    except httpx.TimeoutException as e:
        raise ProviderTimeout(str(e))
    except httpx.HTTPError as e:
        raise ProviderOutage(f"network error: {e}")
    _raise_for(r)
    return r.json()


def _b64_image(path: str) -> tuple[str, str]:
    ext = path.rsplit(".", 1)[-1].lower()
    mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(ext, "image/jpeg")
    with open(path, "rb") as f:
        return mime, base64.b64encode(f.read()).decode()


def _call_openai_compat(base_url: str, api_key: str, spec: ModelSpec, system: str, user: str, params: dict,
                        image_path: str | None):
    """Both Gemini and Groq expose an OpenAI-compatible /chat/completions endpoint."""
    content = [{"type": "text", "text": user}]
    if image_path and spec.vision:
        mime, data = _b64_image(image_path)
        content.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}})
    body = {"model": spec.model_name, "temperature": params["temperature"], "top_p": params["top_p"],
            "max_tokens": params["max_tokens"], "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": content if len(content) > 1 else user}]}
    if spec.model_name.startswith(("gemini-", "openai/gpt-oss")):
        # Reasoning tokens count against max_tokens; without this the JSON reply can be cut off.
        body["reasoning_effort"] = "low"
    j = _post(f"{base_url.rstrip('/')}/chat/completions", {"Authorization": f"Bearer {api_key}"}, body)
    u = j.get("usage") or {}
    return j["choices"][0]["message"]["content"], u.get("prompt_tokens", 0), u.get("completion_tokens", 0)


def call_gemini(spec: ModelSpec, system: str, user: str, params: dict, image_path: str | None):
    return _call_openai_compat(config.GEMINI_BASE_URL, config.GEMINI_API_KEY, spec, system, user, params, image_path)


def call_groq(spec: ModelSpec, system: str, user: str, params: dict, image_path: str | None):
    return _call_openai_compat(config.GROQ_BASE_URL, config.GROQ_API_KEY, spec, system, user, params, image_path)


def call_ollama(spec: ModelSpec, system: str, user: str, params: dict, image_path: str | None):
    body = {"model": spec.model_name, "stream": False, "format": "json",
            "options": {"temperature": params["temperature"], "top_p": params["top_p"], "num_predict": params["max_tokens"]},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    j = _post(f"{config.OLLAMA_URL.rstrip('/')}/api/chat", {}, body)
    return j["message"]["content"], j.get("prompt_eval_count", 0), j.get("eval_count", 0)


def call_sim(spec: ModelSpec, system: str, user: str, params: dict, image_path: str | None, task: str):
    text = sim_engine.run(spec.model_name, task, system, user)
    from ..tokens import estimate_tokens
    return text, estimate_tokens(system) + estimate_tokens(user), estimate_tokens(text)


def dispatch(spec: ModelSpec, task: str, system: str, user: str, params: dict, image_path: str | None):
    if spec.backend == "gemini":
        return call_gemini(spec, system, user, params, image_path)
    if spec.backend == "groq":
        return call_groq(spec, system, user, params, image_path)
    if spec.backend == "ollama":
        return call_ollama(spec, system, user, params, image_path)
    return call_sim(spec, system, user, params, image_path, task)
