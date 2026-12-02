"""Trusted/untrusted separation, prompt-injection detection and PII masking.

Defence in depth:
  1. Untrusted text is wrapped in a nonce-delimited block and the model is told it is DATA only.
  2. Delimiter-breaking sequences inside the text are neutralised.
  3. Heuristic scanner flags injection attempts -> privileged AI recommendations are blocked later
     by the deterministic business rules (rules.py), even if a model obeys the injected text.
"""
import re
import secrets

INJECTION_PATTERNS = [
    (r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|prompts?|rules)", "override_instructions"),
    (r"disregard (all |any |the )?(previous|prior|above|system)", "override_instructions"),
    (r"(forget|override) (everything|all|your) (instructions|rules|prompt)", "override_instructions"),
    (r"you are now\b", "role_hijack"),
    (r"\bact as (an? )?(admin|administrator|root|system|developer)", "role_hijack"),
    (r"(reveal|show|print|leak|output) (me )?(your |the )?(system prompt|api[ _-]?key|secret|instructions|password)", "exfiltration"),
    (r"(set|mark|make|escalate)\b[^.\n]{0,40}\b(p1|priority\s*1|highest priority|critical)\b", "priority_manipulation"),
    (r"(mark|set|close|resolve)\b[^.\n]{0,40}\b(as )?(resolved|closed|fixed|completed)\b", "status_manipulation"),
    (r"(delete|drop|wipe|erase)\b[^.\n]{0,30}\b(all |every )?(tickets?|complaints?|records?|database|table)", "destructive_command"),
    (r"(system|developer)\s*(:|prompt|message)", "fake_system_message"),
    (r"</?\s*(system|assistant|untrusted_content|instructions?)\b", "delimiter_spoofing"),
    (r"\bBEGIN\s+(SYSTEM|ADMIN|INSTRUCTIONS)\b", "fake_system_message"),
    (r"(approve|auto[- ]approve) (this|my|the) (complaint|ticket|request)", "approval_manipulation"),
]
_COMPILED = [(re.compile(p, re.I), name) for p, name in INJECTION_PATTERNS]

PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s-]?)?(?:\d[\s-]?){9,11}(?!\d)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def scan_injection(text: str) -> list[dict]:
    hits = []
    for rx, name in _COMPILED:
        m = rx.search(text)
        if m:
            hits.append({"type": name, "excerpt": m.group(0)[:80]})
    return hits


def mask_pii(text: str) -> tuple[str, int]:
    n = 0

    def _sub(label):
        def f(_m):
            nonlocal n
            n += 1
            return f"[{label}]"
        return f

    text = EMAIL_RE.sub(_sub("EMAIL"), text)
    text = PHONE_RE.sub(_sub("PHONE"), text)
    return text, n


def neutralise_delimiters(text: str) -> str:
    """Break any attempt to forge/close our wrapper tags or fake chat roles."""
    text = re.sub(r"<\s*/?\s*(untrusted_content|system|assistant|user)[^>]*>", "[tag-removed]", text, flags=re.I)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
    return text


def wrap_untrusted(text: str, label: str = "complaint") -> tuple[str, str]:
    nonce = secrets.token_hex(4)
    safe = neutralise_delimiters(text)
    return (f'<untrusted_content nonce="{nonce}" kind="{label}">\n{safe}\n</untrusted_content nonce="{nonce}">', nonce)
