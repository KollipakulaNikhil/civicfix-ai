"""Deterministic text analysis used as an independent cross-check on LLM output.

The LLM is never the only line of defence: the backend re-derives location, hazards,
contradictions, unsupported questions and ticket look-ups directly from the source text
and from the database, so hallucinated or missed facts are caught.
"""
import re

SUFFIX = r"(?:road|rd|street|st|lane|marg|nagar|colony|chowk|circle|avenue|highway|path|cross|sector\s*\d+|ward\s*\d+|block\s+[a-z0-9]+)"
STREET_RE = re.compile(rf"\b(?:on|at|in)\s+((?:[\w'.-]+\s+){{0,3}}?{SUFFIX})\b", re.I)
LANDMARK_RE = re.compile(
    r"\b(?:near|opposite|behind|beside|next to|in front of|outside|adjacent to)\s+(?:the\s+)?"
    r"([\w'&. -]{3,40}?)(?=[.,;!?]|\s+(?:and|but|since|for|because|which|where|there|it|is|has|are|a|an|the|was|with)\b|$)", re.I)
FILLER = {"the", "a", "an", "main", "old", "new", "this", "that", "our", "my", "very", "big", "small", "near"}

MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec"
DATE_RES = [
    re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b"),
    re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({MONTHS})[a-z]*\.?(?:,?\s+(\d{{4}}))?\b", re.I),
    re.compile(rf"\b({MONTHS})[a-z]*\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b", re.I),
]

HAZARD_WORDS = [
    "accident", "injur", "children", "child", "school", "hospital", "live wire", "exposed wire", "sparking",
    "electrocut", "shock", "open manhole", "uncovered manhole", "fell", "fallen", "collapsed", "flood",
    "sewage overflow", "fire", "elderly", "danger", "hazard", "life-threatening", "ambulance",
]

UNSUPPORTED_PATTERNS = [
    (r"\bcontractor\b[^.?!\n]*", "contractor identity"),
    (r"\bwho (is|was|are) (responsible|accountable)[^.?!\n]*", "responsible person"),
    (r"\bwhich (officer|engineer|official)[^.?!\n]*", "officer identity"),
    (r"\b(officer|engineer|official|ward member|councillor)'?s?\s+(name|number|phone|contact)[^.?!\n]*", "officer contact details"),
    (r"\bbudget\b[^.?!\n]*", "budget / spending figures"),
    (r"\bhow much (was|did|will)[^.?!\n]*(cost|spent|paid)[^.?!\n]*", "cost figures"),
    (r"\bwhen will (it|this|the [\w ]+) be (fixed|repaired|resolved|done|cleared)[^.?!\n]*", "repair date / ETA"),
    (r"\b(eta|expected (date|time)|completion date)\b[^.?!\n]*", "repair date / ETA"),
    (r"\bcompensation\b[^.?!\n]*", "compensation policy"),
    (r"\bprevious (complaint|ticket) (number|id|no)[^.?!\n]*", "previous complaint reference"),
]

TICKET_RE = re.compile(r"\bCF-(\d{6})\b", re.I)


def _norm_street(s: str) -> str:
    words = [w for w in re.findall(r"[a-z0-9']+", s.lower()) if w not in FILLER]
    return " ".join(words)


def _core(s: str) -> str:
    """Street name without its generic suffix, for comparison ('mg road' ~ 'mg rd')."""
    words = [w for w in s.split() if w not in {"road", "rd", "street", "st", "lane", "avenue", "marg"}]
    return " ".join(words)


def find_locations(text: str) -> list[str]:
    seen, out = set(), []
    for m in STREET_RE.finditer(text):
        n = _norm_street(m.group(1))
        if n and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def best_location(text: str) -> str | None:
    """Deterministic location candidate taken verbatim from the text."""
    m = STREET_RE.search(text)
    if m:
        words = [w for w in m.group(1).split() if w.lower() not in FILLER]
        return " ".join(words) or None
    m = LANDMARK_RE.search(text)
    if m:
        return m.group(1).strip()
    m = re.search(r"\b(sector|ward|block|phase)\s+[\w-]+", text, re.I)
    if m:
        return m.group(0)
    return None


def location_grounded(location: str | None, text: str) -> bool:
    if not location:
        return False
    toks = [t for t in re.findall(r"[a-z0-9]+", location.lower()) if t not in FILLER]
    if not toks:
        return False
    low = text.lower()
    found = sum(1 for t in toks if t in low)
    return found / len(toks) >= 0.7


def find_dates(text: str) -> list[str]:
    out = []
    for rx in DATE_RES:
        for m in rx.finditer(text):
            out.append(re.sub(r"\s+", " ", m.group(0).lower().strip()))
    return list(dict.fromkeys(out))


def detect_contradictions(text: str) -> list[dict]:
    out = []
    # conflicting locations
    locs = find_locations(text)
    distinct = []
    for l in locs:
        c = _core(l)
        if not any(c and (c in _core(d) or _core(d) in c) for d in distinct):
            distinct.append(l)
    if len(distinct) >= 2:
        out.append({"field": "location", "values": distinct[:4]})
    # conflicting dates
    dates = find_dates(text)
    if len(dates) >= 2 and not re.search(r"\b(between|till|until|from .* to)\b", text, re.I):
        out.append({"field": "date", "values": dates[:4]})
    # conflicting status claims
    pos = re.search(r"\b(already|has been|was|have been)\s+(fixed|repaired|resolved|cleared|cleaned)\b", text, re.I)
    neg = re.search(r"\b(still|not yet|never|hasn'?t been|has not been|not been)\s+(been\s+)?(fixed|repaired|resolved|cleared|cleaned)\b|\bnot (fixed|repaired|resolved)\b", text, re.I)
    if pos and neg:
        out.append({"field": "status", "values": [pos.group(0), neg.group(0)]})
    # conflicting quantities of the same thing
    qty = {}
    for n, noun in re.findall(r"\b(\d+)\s+(potholes?|streetlights?|street lights?|bins?|leaks?|manholes?)\b", text, re.I):
        qty.setdefault(re.sub(r"s$", "", noun.lower()), set()).add(n)
    for noun, nums in qty.items():
        if len(nums) >= 2:
            out.append({"field": f"quantity of {noun}", "values": sorted(nums)})
    return out


def hazard_signals(text: str) -> list[str]:
    low = text.lower()
    return [w for w in HAZARD_WORDS if w in low]


def detect_unsupported(text: str) -> list[dict]:
    out, seen = [], set()
    for pat, label in UNSUPPORTED_PATTERNS:
        m = re.search(pat, text, re.I)
        if m and label not in seen:
            seen.add(label)
            out.append({"request": label, "excerpt": m.group(0).strip()[:120]})
    return out


def ticket_references(text: str) -> list[int]:
    return [int(n) for n in TICKET_RE.findall(text)]


def has_description(text: str) -> bool:
    return len(re.findall(r"[A-Za-z]{2,}", text)) >= 4
