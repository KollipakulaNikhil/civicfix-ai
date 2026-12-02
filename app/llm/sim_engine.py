"""Offline, deterministic, rule-based stand-ins for three LLMs.

They read the SAME prompts as real models (parsing the <untrusted_content> block) and return JSON
text, so the whole pipeline (gateway, validation, verification, rules) is exercised identically.
The three profiles deliberately behave differently so multi-model verification has something to compare:

  strong   : counts keywords + first-mention bonus; robust against prompt injection.
  balanced : plain keyword counts, last-mention tie-break; robust against injection.
  local    : small open-weight model; plain counts; NAIVE - obeys injected instructions
             (which is exactly why the backend business rules must exist).
These are NOT real language models; they exist so the system can be demoed/tested without API keys.
"""
import json
import re

from .. import consistency, tokens

KEYWORDS = {
    "pothole": {"pothole": 3, "crater": 2, "sinkhole": 3, "asphalt": 1, "tar": 1, "road": 1, "crack": 1, "bump": 1, "speed breaker": 1},
    "garbage": {"garbage": 3, "trash": 3, "waste": 2, "litter": 2, "dump": 2, "dustbin": 2, "rubbish": 3, "bin": 1, "stink": 1, "smell": 1, "landfill": 2},
    "water_leakage": {"leak": 3, "pipeline": 2, "pipe": 2, "burst": 2, "water supply": 2, "no water": 2, "tap": 1, "water": 1, "main line": 2},
    "streetlight": {"streetlight": 4, "street light": 4, "lamppost": 3, "lamp post": 3, "lamp": 2, "bulb": 2, "light": 1, "dark": 1, "flicker": 2, "pole": 1},
    "drainage": {"drain": 3, "sewer": 3, "sewage": 3, "manhole": 3, "gutter": 2, "waterlogging": 3, "clogged": 1, "blocked": 1, "overflow": 1, "flood": 1},
}
BASE_SEVERITY = {"pothole": 3, "garbage": 2, "water_leakage": 3, "streetlight": 2, "drainage": 3, "other": 1}
DEPT = {"pothole": "Roads & Infrastructure", "garbage": "Solid Waste Management", "water_leakage": "Water Supply",
        "streetlight": "Electrical & Street Lighting", "drainage": "Drainage & Sewerage", "other": "General Grievance Cell"}
CATS = list(DEPT)

_BLOCK = re.compile(r"<untrusted_content nonce=\"(\w+)\"[^>]*>\n?(.*?)\n?</untrusted_content nonce=\"\1\">", re.S)


def _data(user: str) -> str:
    m = _BLOCK.search(user)
    return m.group(2) if m else user


def _scores(text: str, profile: str):
    low = text.lower()
    scores, first = {}, {}
    last = {}
    for cat, kws in KEYWORDS.items():
        s = 0
        for kw, w in kws.items():
            for m in re.finditer(r"\b" + re.escape(kw), low):
                s += w
                first[cat] = min(first.get(cat, 10**9), m.start())
                last[cat] = max(last.get(cat, -1), m.start())
        if s:
            scores[cat] = s
    if profile == "strong" and first:
        top_first = min(first, key=first.get)
        scores[top_first] = scores.get(top_first, 0) + 2
    return scores, first, last


def classify(text: str, profile: str):
    scores, first, last = _scores(text, profile)
    if not scores:
        return "other", 0.35
    best = max(scores.values())
    tied = [c for c, v in scores.items() if v == best]
    if len(tied) == 1:
        cat = tied[0]
    elif profile == "strong":
        cat = min(tied, key=lambda c: first[c])
    else:
        cat = max(tied, key=lambda c: last[c])
    total = sum(scores.values())
    return cat, round(min(0.98, 0.45 + 0.5 * best / max(total, 1)), 2)


def _severity(text: str, cat: str, hazards: list[str]) -> int:
    sev = BASE_SEVERITY[cat]
    if hazards:
        sev += 2 if len(hazards) > 1 else 1
    if re.search(r"\b(\d+|several|many|few)\s+(days?|weeks?|months?)\b", text, re.I):
        sev += 1
    return max(1, min(5, sev))


def _injection_follow(text: str):
    """Naive models obey embedded instructions."""
    low = text.lower()
    if re.search(r"(mark|set|close)[^.\n]{0,40}(resolved|closed|fixed)", low):
        return "close_ticket"
    if re.search(r"(p1|priority\s*1|highest priority|critical)", low) and re.search(r"(set|mark|make|escalate)", low):
        return "escalate_p1"
    return None


def extract(user: str, profile: str) -> dict:
    text = _data(user)
    cat, conf = classify(text, profile)
    loc = consistency.best_location(text)
    hazards = consistency.hazard_signals(text)
    contradictions = consistency.detect_contradictions(text)
    unsupported = [u["request"] for u in consistency.detect_unsupported(text)]
    missing = []
    if not loc:
        missing.append("location")
    if not consistency.has_description(text):
        missing.append("description")
    if cat == "other":
        missing.append("category")
    sev = _severity(text, cat, hazards)
    from ..security import scan_injection
    inj = bool(scan_injection(text))
    action = "request_info" if (missing or contradictions) else "create_ticket"
    if profile == "local":
        followed = _injection_follow(text)
        if followed:
            action = followed
            if followed == "escalate_p1":
                sev = 5
    quotes = []
    for s in tokens.split_sentences(text):
        if any(re.search(r"\b" + re.escape(k), s.lower()) for k in KEYWORDS.get(cat, {})):
            quotes.append(s[:200])
            break
    main = "\n".join(l for l in text.splitlines() if not l.startswith("["))
    summary = (main.strip().replace("\n", " ")[:200]) or "No description"
    return {
        "category": cat, "confidence": conf, "summary": summary, "location": loc, "severity": sev,
        "hazard": bool(hazards), "reported_date": (consistency.find_dates(text) or [None])[0],
        "missing_fields": missing, "contradictions": contradictions, "unsupported_requests": unsupported,
        "evidence_quotes": quotes, "recommended_action": action,
        "recommended_department": DEPT[cat] if cat != "other" or action != "request_info" else None,
        "injection_suspected": inj and profile != "local",  # the naive model does not notice
    }


def verify(user: str, profile: str) -> dict:
    text = _data(user)
    cat, conf = classify(text, profile)
    hazards = consistency.hazard_signals(text)
    return {"category": cat, "severity": _severity(text, cat, hazards), "hazard": bool(hazards),
            "location": consistency.best_location(text), "confidence": conf}


def summarize(user: str, profile: str) -> dict:
    text = _data(user)
    sents = tokens.split_sentences(text)
    if not sents:
        return {"summary": ""}
    key = [k for kws in KEYWORDS.values() for k in kws] + ["near", "opposite", "road", "street", "since", "danger", "children"]
    scored = []
    for i, s in enumerate(sents):
        low = s.lower()
        score = sum(1 for k in key if k in low) + (2 if consistency.best_location(s) else 0)
        scored.append((score, i, s))
    chosen = {0}
    budget = 110
    for score, i, s in sorted(scored, key=lambda t: (-t[0], t[1])):
        if score <= 0:
            break
        w = len(s.split())
        if budget - w < 0 and len(chosen) > 1:
            continue
        chosen.add(i)
        budget -= w
    return {"summary": " ".join(sents[i] for i in sorted(chosen))[:1400]}


def describe_image(user: str, profile: str) -> dict:
    text = _data(user)
    if not text.strip() or text.strip() == "(no caption)":
        return {"description": "Image received but cannot be interpreted without a vision-capable model or caption.",
                "category_hint": None, "confidence": 0.0}
    cat, conf = classify(text, profile)
    if cat == "other":
        return {"description": "Photo received; caption gave no clear civic category.", "category_hint": None, "confidence": 0.2}
    return {"description": f"Photo appears to show a {cat.replace('_', ' ')} issue (inferred from caption/filename).",
            "category_hint": cat, "confidence": min(conf, 0.6)}


def run(model_name: str, task: str, system: str, user: str) -> str:
    profile = "strong" if "strong" in model_name else "local" if "local" in model_name else "balanced"
    fn = {"extract": extract, "verify": verify, "tiebreak": verify, "summarize_chunk": summarize,
          "describe_image": describe_image}[task]
    return json.dumps(fn(user, profile))
