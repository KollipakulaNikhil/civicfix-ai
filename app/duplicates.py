"""Duplicate-complaint detection: TF-IDF cosine similarity on text + location token overlap.

Candidates = open master tickets of the same category (never merges across categories).
score = 0.6 * cosine(text) + 0.4 * jaccard(location)   (cosine only when a location is missing)
"""
import re

from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from . import config, db

OPEN_STATUSES = ("OPEN", "IN_PROGRESS", "PENDING_REVIEW")


def _loc_tokens(loc: str | None) -> set[str]:
    stop = {"the", "near", "opposite", "road", "rd", "street", "st", "at", "on", "in", "of", "and"}
    return {t for t in re.findall(r"[a-z0-9]+", (loc or "").lower()) if t not in stop}


def find_duplicate(text: str, category: str, location: str | None, exclude_id: int | None = None) -> dict | None:
    rows = db.q("SELECT id,summary,processed_text,location,status FROM complaints WHERE category=? AND duplicate_of IS NULL "
                f"AND status IN ({','.join('?' * len(OPEN_STATUSES))}) ORDER BY id DESC LIMIT 400",
                (category, *OPEN_STATUSES))
    rows = [r for r in rows if r["id"] != exclude_id]
    if not rows:
        return None
    docs = [f"{r['summary'] or ''} {r['processed_text'] or ''}" for r in rows]
    try:
        vec = TfidfVectorizer(stop_words="english", ngram_range=(1, 2)).fit(docs + [text])
        sims = cosine_similarity(vec.transform([text]), vec.transform(docs))[0]
    except ValueError:      # empty vocabulary
        return None
    mine = _loc_tokens(location)
    best = None
    for r, cos in zip(rows, sims):
        theirs = _loc_tokens(r["location"])
        if mine and theirs:
            jac = len(mine & theirs) / len(mine | theirs)
            score = 0.6 * float(cos) + 0.4 * jac
            # same street named differently is not a duplicate even if the text is similar
            if jac == 0:
                score = min(score, config.DUPLICATE_THRESHOLD - 0.01)
        else:
            score = float(cos)
        if best is None or score > best["score"]:
            best = {"id": r["id"], "ticket": db.ticket_no(r["id"]), "score": round(score, 3),
                    "cosine": round(float(cos), 3), "location": r["location"]}
    return best if best and best["score"] >= config.DUPLICATE_THRESHOLD else None
