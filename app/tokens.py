"""Token estimation and token-aware chunking (no external tokenizer dependency)."""
import re


def estimate_tokens(text: str) -> int:
    """Conservative estimate: ~4 chars/token, floored by word count * 1.3."""
    if not text:
        return 0
    return max(int(len(text) / 4), int(len(text.split()) * 1.3), 1)


_SENT = re.compile(r"(?<=[.!?])\s+|\n+")


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT.split(text) if s and s.strip()]


def chunk_text(text: str, max_tokens: int, overlap_tokens: int = 0) -> list[str]:
    """Greedy sentence-aligned chunking; oversized sentences are hard-split by words."""
    sentences = []
    for s in split_sentences(text):
        if estimate_tokens(s) > max_tokens:
            words = s.split()
            step = max(1, int(max_tokens / 1.4))
            sentences.extend(" ".join(words[i:i + step]) for i in range(0, len(words), step))
        else:
            sentences.append(s)
    chunks, cur, cur_tok = [], [], 0
    for s in sentences:
        t = estimate_tokens(s)
        if cur and cur_tok + t > max_tokens:
            chunks.append(" ".join(cur))
            # carry overlap sentences from the tail of the previous chunk
            tail, tail_tok = [], 0
            for prev in reversed(cur):
                pt = estimate_tokens(prev)
                if tail_tok + pt > overlap_tokens:
                    break
                tail.insert(0, prev)
                tail_tok += pt
            cur, cur_tok = tail, tail_tok
        cur.append(s)
        cur_tok += t
    if cur:
        chunks.append(" ".join(cur))
    return chunks
